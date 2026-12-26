"""One session owner and its foreground TIDAL collection and edit requests."""

import re
import threading
from dataclasses import asdict, replace
from uuid import uuid4

from backend.tidal import TidalBackend
from library_gateway import Gateway, account_key
from library_metadata import display_for, storable_snapshot
from library_snapshot import Operation, Playlist, Snapshot, SyncError, read_problems
from session_settings import error


PATH = "/api/settings/tidal-library"
COLLECTION = PATH + "/collection"
_KINDS = ("track", "album", "artist")
_ALLOWED = ("ready", "daily_failed", "initial", "legacy", "off_confirmed")


def _require(condition):
    if not condition:
        raise ValueError


def _item(value):
    _require(isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,18}", value))
    return value


def _title(value):
    _require(isinstance(value, str) and 0 < len(value.strip()) <= 128 and "://" not in value
             and value.isprintable())
    return value.strip()


def _blocked_slots(playlists, issues):
    """Identify unavailable tracks by ID and number of playable predecessors."""
    by_key = {p.key: p.tracks for p in playlists}
    groups = {}
    for issue in issues:
        key, position = issue.playlist_key, issue.position
        if not key:
            continue
        slots = groups.setdefault(key, {})
        if (not issue.unavailable or issue.kind != "track" or type(position) is not int
                or not 1 <= position <= len(by_key.get(key, ())) or position in slots
                or by_key[key][position - 1] != issue.id):
            raise SyncError("unresolved_playlist")
        slots[position] = issue.id
    return {key: [(n - 1 - skipped, item) for skipped, (n, item) in enumerate(sorted(rows.items()))]
            for key, rows in groups.items()}


def _favorite(snapshot, op):
    name = op.kind + "s"
    items = dict.fromkeys(getattr(snapshot, name))
    if op.action == "add":
        items[op.id] = None
    else:
        items.pop(op.id, None)
    issues = tuple(i for i in snapshot.issues
                   if op.action != "remove" or i.playlist_key or (i.kind, i.id) != (op.kind, op.id))
    return replace(snapshot, version="", issues=issues, **{name: tuple(items)})


def _playlist_op(snapshot, data):
    """Derive complete new order from one-based slots in the host's current view."""
    action = data.pop("op")
    if action == "create":
        _require(data.keys() == {"name"})
        new = Playlist(uuid4().hex, _title(data["name"]), owned=True)
        return Operation("remote", action, "playlist", new.key, "", new)
    key = data.pop("key")
    current = next((p for p in snapshot.playlists if p.key == key), None)
    if action in ("delete", "unfollow"):
        if action == "delete":
            _require(data.pop("confirm") is True)
        _require(not data)
        if not current or current.owned is not (action == "delete") or not current.uuid or not current.revision:
            raise SyncError("playlist_not_editable")
        return Operation("remote", action, "playlist", key, "", current, current.uuid,
                         current.revision, expected_tracks=len(current.tracks))
    if not current or current.owned is not True:
        raise SyncError("playlist_not_editable")
    tracks = list(current.tracks)
    destination = None
    if action == "append":
        _require(data.keys() == {"id"})
        item = _item(data["id"])
        if item in tracks:
            raise SyncError("already_present")
        tracks.append(item)
        position = len(tracks)
    else:
        _require(action in ("move", "remove"))
        position = data.pop("position")
        _require(type(position) is int and 1 <= position <= len(tracks))
        item = tracks.pop(position - 1)
        if action == "move":
            destination = data.pop("to_position")
            _require(type(destination) is int and 1 <= destination <= len(tracks) + 1)
            tracks.insert(destination - 1, item)
        else:
            action = "remove_positions"
        _require(not data)
    return Operation("remote", action, "playlist", key, "", replace(current, tracks=tracks),
                     current.uuid, current.revision, (position,), to_position=destination,
                     expected_tracks=len(current.tracks))


def _with_playlist(snapshot, playlist):
    lists = {p.key: p for p in snapshot.playlists}
    lists[playlist.key] = playlist
    return replace(snapshot, playlists=lists.values(), version="")


def _without_playlist(snapshot, key):
    return replace(snapshot, playlists=[p for p in snapshot.playlists if p.key != key],
                   issues=[i for i in snapshot.issues if i.playlist_key != key], version="")


def _removed(view, key):
    return replace(view, local=_without_playlist(view.local, key),
                   baseline=_without_playlist(view.baseline, key),
                   mapping={k: v for k, v in view.mapping.items() if k != key},
                   unresolved=tuple(i for i in view.unresolved if i.playlist_key != key))


def _summary(p, *, remote=False):
    value = dict(name=p.name, count=len(p.tracks), owned=p.owned)
    value["uuid" if remote else "key"] = p.uuid if remote else p.key
    return value


def _collection(snapshot, display, sort_fields):
    def row(kind, item):
        result = dict(id=item, type=kind, **display.get((kind, item), {}))
        if cover_id := result.pop("cover_id", None):
            result["cover" if kind == "track" else "image_url"] = TidalBackend.catalog_artwork({"cover": cover_id})
        return result

    def playlist(p):
        tracks = [dict(row("track", item), position=n) for n, item in enumerate(p.tracks, 1)]
        result = dict(_summary(p), tracks=tracks, **sort_fields.get(("playlist", p.uuid), {}))
        artwork = display.get(("playlist", p.uuid), {})
        square = artwork.get("cover_id")
        wide = artwork.get("wide_id")
        if square or wide:
            source = {"squareImage": square, "image": wide}
            result["image_url"] = TidalBackend.catalog_artwork(source)
            if square and wide:
                result["image_fallback_url"] = TidalBackend.catalog_artwork(source, playlist_wide=True)
        elif cover := next((t["cover"] for t in tracks if t.get("cover")), None):
            result["image_url"] = cover
        return result

    result = {kind + "s": [{**row(kind, item), **sort_fields.get((kind, item), {})}
                           for item in getattr(snapshot, kind + "s")]
              for kind in _KINDS}
    result["playlists"] = [playlist(p) for p in snapshot.playlists]
    return result


class SessionLibrary:
    """One owner epoch. Only foreground reads may run alongside a mutation."""

    paths = (PATH, COLLECTION)
    actions = ("refresh", "edit", "shelf")

    def __init__(self, host, store, *, signed_out=False):
        self.host, self.store, self.main = host, store, host.main
        self.signed_out = signed_out
        self._lock = host.lock if signed_out else host.settings.library
        self._reading = threading.Lock()
        self._transport = threading.Lock()
        self._active = self._switching = False
        self.pending = self.direction = None
        self._pending_replace = False
        self.revision = 0
        # Only an uncertain whole-list write carries a target for readback.
        self._unchecked_playlists = {}
        self._failed_removal = None
        self._directory = {}
        self._opened = {}
        # Per-category RAM is independent of the strict sync baseline.
        self._favorite_shelves = {}
        self.online = Snapshot()
        self._online_loaded = False
        self._known_absent = frozenset()
        self._editing = False
        self.failure = ""
        if signed_out:
            self.owner, self.marker = uuid4().hex, uuid4().hex
            self.key, self.backend = "", None
        else:
            self.owner = host.remote._epoch
            self.backend = host.remote._io.backend
            self.session = self.backend.session
            self.generation = getattr(self.backend, "_playback_generation", None)
            self.marker = self.main._tidal_library_account_marker()
            self.key = account_key(host.remote._io._scope.account)
            self.market = host.remote._io._scope.market
        self._restore()
        if self.status == "ready":
            self._publish_ids(self._view().local)

    # The online and sync editions both replace display on restore. Keep
    # collection sort metadata in RAM only, scoped to that same lifetime.
    @property
    def display(self):
        return self._display

    @display.setter
    def display(self, labels):
        self._display = labels
        self._sort_fields = {}

    def _view(self):
        return None

    def _restore(self):
        self.display = {}
        if self.signed_out:
            self.status = "reauth_required" if self.host.identity else "login_required"
        else:
            self.status = "off_confirmed"

    def matches(self, scope):
        return bool(account_key(scope.account))

    def login(self, *, reauthorize):
        self._restore()

    def restore_login(self):
        self._restore()

    def unbind(self):
        link = self.main.APP_INSTANCE.session_link
        link.identity = None
        link.library = type(self)(link, self.store, signed_out=True)

    def _current(self):
        app = self.main.APP_INSTANCE
        if app.session_host is not self.host:
            return False
        if self.signed_out:
            return (not self.host.closed and self.host.library is self
                    and not self.host.cleanup and not self.host.attempt)
        return (self.same_owner() and self.host.settings.authorized() and bool(self.marker)
                and self.market == self.host.remote._io._scope.market
                and self.marker == self.main._tidal_library_account_marker())

    def same_owner(self):
        """Local identity checks that survive revocation and a cleared SDK user."""
        user = getattr(self.session, "user", None)
        return (self.owner == self.host.remote._epoch and self.backend is self.main.APP_INSTANCE.backend
                and self.backend is self.host.remote._io.backend and self.backend.session is self.session
                and getattr(self.backend, "_playback_generation", None) is self.generation
                and (user is None or str(getattr(user, "id", "")) == self.host.remote._io._scope.account))

    def _gateway(self):
        gateway = Gateway(self.backend, self._current)
        if (not self.key or gateway.account() != self.key or gateway.market != self.market
                or not self._current()):
            raise SyncError("account_changed")
        return gateway

    def can_start(self):
        return (not self._switching and self.status in _ALLOWED and not self.host.stopping.is_set()
                and self.main.APP_INSTANCE.session_host is self.host and self.owner == self.host.remote._epoch)

    def admit_command(self):
        # Reserve the GLib turn before an HTTP mode change can see idle.
        with self._transport:
            if not self.can_start():
                return False
            self._active = True
            return True

    def observe(self, state, ticket):
        pass

    def _status(self, view=None):
        active = not self.signed_out and self._current()
        status = self.status if self.signed_out or active else "reauth_required"
        caps = Gateway(self.backend, self._current).capabilities() if active else {}
        return dict(ok=True, account=self.marker, owner=self.owner, status=status, mode="off",
                    can_start=active and self.can_start(), capabilities=caps, bound=active,
                    shelf_reads=status == "off_confirmed",
                    unresolved=len(self.online.issues), revision=self.revision, reason=self.failure)

    def _source(self):
        if self.status in ("legacy", "off_confirmed", "initial"):
            return self.online
        view = self._view()
        if not view:
            raise SyncError("storage_unavailable")
        return view.local

    def _results(self, checked=False):
        view = self._view()
        status = self._status(view)
        if status["mode"] == "off" or status["status"] == "initial":
            source, issues = self.online, self.online.issues
        else:
            if not view:
                raise SyncError("storage_unavailable")
            if status["mode"] == "sync" and (not status["can_start"] or not self._confirmed(view)):
                raise SyncError("library_choice_required")
            source, issues = view.local, view.unresolved
        # The initial OFF/legacy buffer may contain just one acknowledged edit.
        # Only a successful whole read can establish its membership and counts.
        return dict(status, collection=_collection(source, self.display, self._sort_fields), checked=checked,
                    collection_complete=source is not self.online or self._online_loaded,
                    issues=[asdict(i) for i in issues])

    def _publish_ids(self, source):
        self._favorite_shelves.clear()
        for kind in _KINDS:
            setattr(self.backend, f"fav_{kind}_ids", set(getattr(source, kind + "s")))

    def favorite_ids(self):
        """Read RAM only. An unscanned TIDAL collection has no negative evidence."""
        if self.status in ("legacy", "off_confirmed", "initial"):
            complete, source, absent = self._online_loaded, self.online, self._known_absent
            ids = {kind + "_ids": list(getattr(source, kind + "s")) for kind in _KINDS}
            if not complete and absent:
                ids["known_absent"] = [dict(type=k, id=item) for k, item in sorted(absent)]
        else:
            complete = self.status in ("ready", "daily_failed") and self._current()
            ids = {kind + "_ids": list(getattr(self.backend, "fav_" + kind + "_ids", ())) if complete else []
                   for kind in _KINDS}
        if complete or self.status in ("legacy", "off_confirmed", "initial"):
            for kind, values in self._favorite_shelves.copy().items():
                ids[kind + "_ids"] = list(values)
        return dict(ids, collection_complete=complete)

    def _record_favorite(self, op):
        if op.kind in self._favorite_shelves:
            values = dict.fromkeys(self._favorite_shelves[op.kind])
            if op.action == "add":
                values[op.id] = None
            else:
                values.pop(op.id, None)
            self._favorite_shelves[op.kind] = tuple(values)

    def _online_edit(self, result, op):
        if not self._online_loaded and op.kind in _KINDS:
            key = {(op.kind, op.id)}
            self._known_absent = (self._known_absent | key if op.action == "remove"
                                  else self._known_absent - key)
        self.online = result

    def _accept_read(self, view, fresh, gateway):
        self.online = fresh
        self._online_loaded = True
        self._known_absent = frozenset()
        self.display = display_for(fresh, gateway.display, self.display)

    def _shelf(self, data):
        name = data.pop("shelf")
        revision = data.pop("revision")
        key = data.pop("key") if name == "playlist" else None
        _require(not data and name in ("tracks", "albums", "artists", "playlists", "playlist")
                 and type(revision) is int and (name != "playlist" or isinstance(key, str)))

        favorite = name in ("tracks", "albums", "artists")

        def guard():
            if not self._current():
                raise SyncError("account_changed")
            if (not self.can_start() or not favorite and self.status != "off_confirmed"
                    or self.status in ("ready", "daily_failed") and not self._confirmed(self._view())):
                raise SyncError("library_choice_required")
            if revision != self.revision:
                raise SyncError("stale_revision")

        with self._lock:
            guard()
            gateway = self._gateway()
            directory = self._directory.get(key)
            if name == "playlist" and not directory:
                raise SyncError("stale_revision")
            if name == "playlist":
                # Retire the previous edit ticket immediately. Only the newest
                # request for this key can publish a replacement.
                pending = self._opened[key] = (directory, None, None)
        # No provider calls under the owner's edit lock. Each shelf has a
        # private SDK view so a stalled page cannot block another category.
        source, labels, counts, detail = gateway.shelf(name, directory)
        reason = detail["reason"]
        with self._lock:
            guard()
            if gateway.account() != self.key:
                raise SyncError("account_changed")
            rows = _collection(source, display_for(source, labels, self.display),
                               getattr(gateway, "sort_fields", {}))
            if name == "playlists":
                entries = {p.key: (p, counts[p.key]) for p in source.playlists}
                self._directory = {**self._directory, **entries} if reason else entries
                for row in rows[name]:
                    row.pop("tracks")
                    row["count"] = sum(counts[row["key"]])
                self._opened = {k: value for k, value in self._opened.items()
                                if k in self._directory and value[0] == self._directory[k]}
            elif name == "playlist":
                if self._directory.get(key) != directory or self._opened.get(key) is not pending:
                    raise SyncError("stale_revision")
                playlist, = source.playlists
                row, = rows["playlists"]
                # Only the exact verified order seen by this client may be
                # used for edits. Partial browsing never changes self.online.
                if (not reason and playlist.revision and playlist.owned is not None
                        and all(i.unavailable for i in source.issues)):
                    # A new verified read permits a new manual confirmation.
                    # Never replay a mutation, or unblock an unrelated key.
                    self._unchecked_playlists.pop(key, None)
                    if self._failed_removal == (key, self.failure):
                        self.failure = ""
                        self._failed_removal = None
                    ticket = uuid4().hex
                    self._opened[key] = (directory, source, ticket)
                    row["ticket"] = ticket
            field = "playlists" if name == "playlist" else name
            if favorite and not reason:
                kind = name[:-1]
                self._favorite_shelves[kind] = getattr(source, name)
                self._known_absent = frozenset(pair for pair in self._known_absent if pair[0] != kind)
            return dict(self._status(), shelf=name, shelf_complete=not reason, collection_complete=False,
                        collection={field: rows[field]}, issues=[asdict(i) for i in source.issues],
                        **detail)

    def _refresh(self):
        if self.status == "unbound":
            with self._lock:
                if not self._current():
                    raise SyncError("account_changed")
                return self._results()
        if not self._reading.acquire(blocking=False):
            raise SyncError("busy")
        try:
            # Only this private gateway is used outside the mutation lock.
            # The GLib owner and a heart tap can run while the provider reads.
            with self._lock:
                if not self.can_start():
                    raise SyncError("library_choice_required")
                view, revision = self._view(), self.revision
                gateway = self._gateway()
                read = gateway.snapshot
                if self.status in ("ready", "daily_failed") and self._confirmed(view):
                    read = getattr(gateway, "daily_snapshot", read)
            fresh = storable_snapshot(read())
            with self._lock:
                if not self._current() or gateway.account() != self.key:
                    raise SyncError("account_changed")
                if revision != self.revision or view and view.revision != self._view().revision:
                    return self._results()
                synced = self.status in ("ready", "daily_failed")
                try:
                    if problems := read_problems(fresh):
                        raise SyncError(problems[0].reason)
                    if fresh.market not in (None, gateway.market):
                        raise SyncError("market_changed")
                    self.failure = ""
                    self._accept_read(view, fresh, gateway)
                    self._sort_fields = getattr(gateway, "sort_fields", {}).copy()
                    source = self._source()
                    self._unchecked_playlists.clear()
                    self._failed_removal = None
                    self._opened.clear()
                    self._directory.clear()
                    self._publish_ids(source)
                    self.revision += 1
                    return self._results(checked=True)
                except SyncError as exc:
                    if not self._current():
                        raise
                    self.failure = str(exc)
                    if synced:
                        self.status = "daily_failed"
                    return self._results()
        finally:
            self._reading.release()

    def _edit(self, data, *, favorite=False):
        if (self.status not in (*_ALLOWED, "unbound") and not self._editing) or self._switching:
            raise SyncError("library_choice_required")
        kind = data.pop("type")
        if favorite:
            _require(kind in _KINDS)
        source = self._source()
        local = self.status == "unbound"
        view = None if source is self.online else self._view()
        whole = kind == "playlist" and data.get("op") in ("delete", "unfollow")
        scoped = whole and "ticket" in data
        if scoped:
            opened = self._opened.get(data["key"])
            if (view or self.status != "off_confirmed" or not opened or opened[1] is None
                    or opened[2] != data.pop("ticket")):
                raise SyncError("stale_revision")
            source = opened[1]
        if kind == "playlist":
            if whole and self.status not in ("ready", "off_confirmed"):
                raise SyncError("login_required" if local else "library_choice_required")
            revision = data.pop("revision")
            if type(revision) is not int or revision != self.revision:
                raise SyncError("stale_revision")
            op = _playlist_op(source, data)
            if op.id in self._unchecked_playlists:
                return error("unconfirmed", 502)
            if whole and view:
                self._check_removal(view, op.playlist)
            elif view and not local and op.action != "create" and view.mapping.get(op.id) != op.remote_uuid:
                raise SyncError("missing_mapping")
            issues = [i for i in (view.unresolved if view else source.issues) if i.playlist_key == op.id]
            if issues:
                if not whole:
                    raise SyncError("unresolved_playlist")
                _blocked_slots((op.playlist,), issues)
                if view:
                    # Accepted unavailable slots can exist only locally. The
                    # UUID, owner and provider revision still have to match.
                    op = replace(op, expected_tracks=None)
        else:
            _require(kind in _KINDS and data.keys() == {"id", "favorite"}
                     and type(data["favorite"]) is bool)
            op = Operation("remote", "add" if data["favorite"] else "remove", kind, _item(data["id"]), "")
        if not self._current():
            raise SyncError("account_changed")
        if not local:
            gateway = self._gateway()
            if view and view.baseline.market not in (None, gateway.market):
                raise SyncError("market_changed")
            receipt = gateway.apply(op, check_title=True) if scoped else gateway.apply(op)
            if not self._current() or gateway.account() != self.key:
                raise SyncError("account_changed")
            if not receipt.ok or kind == "playlist" and (
                    not whole and not receipt.revision or not receipt.remote_uuid or
                    op.action != "create" and receipt.remote_uuid != op.remote_uuid or
                    op.action == "append" and receipt.added != (op.playlist.tracks[-1],)):
                self.failure = receipt.reason or "unconfirmed"
                self._failed_removal = (op.id, self.failure) if scoped else None
                if kind == "playlist" and op.remote_uuid:
                    # An already running refresh can predate the failed edit.
                    self.revision += 1
                    self._unchecked_playlists[op.id] = op.playlist if whole and view and receipt.uncertain else None
                return error("favorite_unconfirmed" if favorite else self.failure, 502)
        sort_fields = self._sort_fields
        if whole:
            if view:
                view = _removed(view, op.id)
                result = view.local
            else:
                result = _without_playlist(self.online if scoped else source, op.id)
                self._opened.pop(op.id, None)
                self._directory.pop(op.id, None)
                self.display = display_for(result, {}, self.display)
        elif kind == "playlist":
            playlist = op.playlist
            if not local:
                playlist = replace(playlist, uuid=receipt.remote_uuid, revision=receipt.revision)
            result = _with_playlist(source, playlist)
            if view and not local:
                view = replace(view, mapping={**view.mapping, op.id: playlist.uuid},
                               baseline=_with_playlist(view.baseline, playlist))
        else:
            result = _favorite(source, op)
            if view and not local:
                issues = tuple(i for i in view.unresolved
                               if i.playlist_key or (i.kind, i.id) != (kind, op.id))
                view = replace(view, baseline=_favorite(view.baseline, op), unresolved=issues)
        if view:
            prune = (whole or op.action in ("remove", "remove_positions")) and self._confirmed(view)
            self._commit(replace(view, local=result), display={} if prune else None)
        else:
            self._online_edit(result, op)
        # A confirmed edit may prune display, but unrelated rows still
        # have the same provider dates. Never invent an edit timestamp.
        self._sort_fields = sort_fields
        if kind == "playlist":
            key = (kind, op.remote_uuid)
            if whole:
                sort_fields.pop(key, None)
            elif key in sort_fields:
                sort_fields[key] = {k: v for k, v in sort_fields[key].items() if k != "last_updated"}
        elif op.action == "remove":
            sort_fields.pop((kind, op.id), None)
        self.revision += 1
        if not local:
            if kind in _KINDS:
                self._record_favorite(op)
                ids = set(getattr(self.backend, f"fav_{kind}_ids", ()))
                (ids.add if op.action == "add" else ids.discard)(op.id)
                setattr(self.backend, f"fav_{kind}_ids", ids)
            if whole:
                self.main.invalidate_deleted_playlist(self.backend, op.remote_uuid,
                                                      membership_only=op.action == "unfollow")
                response = self._results()
                if scoped:
                    response["removed_key"] = op.id
                if op.action == "delete":
                    response["deleted_playlist_id"] = op.remote_uuid
                return 200, response
            else:
                self.main.cache_invalidate("mysongs" if kind == "track" else "my" + kind + "s")
        if favorite:
            return 200, dict(ok=True, type=kind, id=op.id, favorite=op.action == "add",
                             account=self.marker, owner=self.owner, revision=self.revision)
        if self._editing and self.status not in _ALLOWED:
            return 200, self._status()
        return 200, self._results()

    def legacy_favorite(self, data):
        """Called under the mutation lock after the old route confirms its write."""
        action = "add" if data["favorite"] else "remove"
        op = Operation("remote", action, data["type"], data["id"], "")
        self._online_edit(_favorite(self.online, op), op)
        self._record_favorite(op)
        if action == "remove":
            self._sort_fields.pop((op.kind, op.id), None)
        self.revision += 1

    def favorite(self, data):
        if not self._lock.acquire(blocking=False):
            return error("busy")
        try:
            self._guard(data)
            return self._edit(data, favorite=True)
        except SyncError as exc:
            return error(str(exc))
        finally:
            self._lock.release()

    def _guard(self, data):
        if data.pop("owner") != self.owner or data.pop("account") != self.marker or not self._current():
            raise SyncError("account_changed")

    def _request(self, req):
        _require(req.path == PATH)
        data = req.read_object()
        action = data.pop("action")
        _require(action in self.actions)
        return action, data

    def handle(self, req):
        if not req._authorized():
            return error("unauthorized", 403)
        if self.main.APP_INSTANCE.session_host is not self.host or getattr(self.host, "probe", None):
            return error("outside_session")
        try:
            if req.command == "GET" and req.path == PATH:
                return 200, self._status()
            if req.command == "GET" and req.path == COLLECTION:
                # Same guard as edits, but no provider read or storage window.
                # Keep the settings GET small and the OFF buffer TIDAL-only.
                with self._lock:
                    if not self._current():
                        raise SyncError("account_changed")
                    if self.status not in ("ready", "daily_failed"):
                        return 200, self._status()
                    if self._gateway().market != self.market:
                        raise SyncError("market_changed")
                    result = self._results()
                    if not self._current():
                        raise SyncError("account_changed")
                    return 200, result
            _require(req.command == "POST")
            action, data = self._request(req)
            self._guard(data)
            if self.signed_out and (action not in ("refresh", "edit") or self.status != "unbound"):
                return error("login_required")
            if action == "shelf":
                return 200, self._shelf(data)
            if action == "refresh":
                _require(not data)
                return 200, self._refresh()
            if not self._lock.acquire(blocking=False):
                return error("busy")
            try:
                if not self._current():
                    raise SyncError("account_changed")
                if action == "edit":
                    return self._edit(data)
                result = self._extra(action, data, req)
                if not self._current():
                    raise SyncError("account_changed")
                return 200, result
            finally:
                self._lock.release()
        except SyncError as exc:
            return error(str(exc))
        except OverflowError:
            return error("too_large", 413)
        except (ValueError, OSError, KeyError, TypeError, RecursionError):
            return error("invalid_request", 400)
