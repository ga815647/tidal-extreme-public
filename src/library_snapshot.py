"""Collection snapshots, online operations and completeness checks."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import astuple, dataclass, field
from datetime import datetime, timezone


def valid_display_text(text) -> bool:
    """Keep Unicode space separators inside names, never controls or locations."""
    return (type(text) is str and bool(text.strip()) and "://" not in text
            and (text.isprintable() or all(c.isprintable() or unicodedata.category(c) == "Zs" for c in text)))


def _id(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("Expected a string or integer ID")
    return str(value).strip()


def _ids(values):
    if isinstance(values, (str, bytes, bytearray)):
        raise ValueError("Expected a sequence of IDs")
    return map(_id, values)


def _utc(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Expected a timezone-aware timestamp")
    return parsed.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class Issue:
    """An unresolved item. Only a positive provider result can prove unavailability."""

    kind: str
    id: str
    reason: str
    playlist_key: str | None = None
    position: int | None = None
    unavailable: bool = False

    def __post_init__(self):
        object.__setattr__(self, "id", _id(self.id))
        if self.position is not None and (not self.playlist_key or self.position < 1):
            raise ValueError("Expected a playlist and a one-based position")


@dataclass(frozen=True)
class Playlist:
    key: str
    name: str
    tracks: tuple[str, ...] = ()
    uuid: str | None = None
    owned: bool | None = None
    revision: str | None = None
    modified_at: str | None = None

    def __post_init__(self):
        if not _id(self.key):
            raise ValueError("Missing playlist key")
        object.__setattr__(self, "key", _id(self.key))
        object.__setattr__(self, "tracks", tuple(_ids(self.tracks)))
        if self.uuid is not None:
            object.__setattr__(self, "uuid", _id(self.uuid) or None)
        if self.revision is not None:
            object.__setattr__(self, "revision", str(self.revision))
        if self.modified_at is not None:
            object.__setattr__(self, "modified_at", _utc(self.modified_at))


_FAVORITES = ("tracks", "albums", "artists")


@dataclass(frozen=True)
class Snapshot:
    source: str = "local"
    captured_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    version: str = ""
    complete: bool = False
    warnings: tuple[str, ...] = ()
    tracks: tuple[str, ...] = ()
    albums: tuple[str, ...] = ()
    artists: tuple[str, ...] = ()
    playlists: tuple[Playlist, ...] = ()
    issues: tuple[Issue, ...] = ()
    market: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "captured_at", _utc(self.captured_at))
        object.__setattr__(self, "version", str(self.version))
        for name in ("warnings", "playlists", "issues"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        for name in _FAVORITES:
            ids = tuple(dict.fromkeys(_ids(getattr(self, name))))
            if "" in ids:
                raise ValueError("Missing favorite ID")
            object.__setattr__(self, name, ids)
        if len({p.key for p in self.playlists}) != len(self.playlists):
            raise ValueError("Duplicate playlist key")
        if self.issues or any(p.owned is None or "" in p.tracks for p in self.playlists):
            object.__setattr__(self, "complete", False)

    @property
    def count(self) -> int:
        return sum(len(getattr(self, name)) for name in _FAVORITES) + sum(
            len(p.tracks) for p in self.playlists)

    @property
    def playlist_count(self) -> int:
        return len(self.playlists)

    @property
    def content_hash(self) -> str:
        """Ignore capture metadata, provider revisions and collection display order."""
        body = {name: sorted(getattr(self, name)) for name in _FAVORITES}
        body["playlists"] = sorted(
            (p.key, p.uuid, p.owned, p.name, p.tracks) for p in self.playlists)
        body["issues"] = sorted(map(astuple, self.issues), key=json.dumps)
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_snapshot(**fields) -> Snapshot:
    return Snapshot(**fields)


@dataclass(frozen=True)
class Operation:
    """Playlist id is the permanent local key. Only remote_uuid addresses TIDAL.

    positions lists one-based slots to add in the desired playlist. An edit
    without positions needs the full content or name reconciled.
    """

    target: str
    action: str
    kind: str
    id: str
    expected_version: str
    playlist: Playlist | None = None
    remote_uuid: str | None = None
    expected_revision: str | None = None
    positions: tuple[int, ...] = ()
    dedupe: bool = True
    to_position: int | None = None
    expected_tracks: int | None = None


class SyncError(Exception):
    """A fixed reason code suitable for the foreground caller."""


def read_problems(snapshot):
    if not snapshot.version:
        return tuple(i for i in snapshot.issues if not i.unavailable) or (Issue("snapshot", "remote", "incomplete"),)
    if snapshot.complete:
        return ()
    if not snapshot.issues or not all(i.unavailable for i in snapshot.issues):
        return snapshot.issues or (Issue("snapshot", "remote", "incomplete"),)
    # T3 reports blocked items in their actual slots, after all pages arrived.
    for i in snapshot.issues:
        if i.reason != "unavailable" or i.kind not in ("track", "album") or not i.id:
            return (Issue("snapshot", "remote", "incomplete"),)
        if i.playlist_key:
            playlist = next((p for p in snapshot.playlists if p.key == i.playlist_key), None)
            if (not playlist or i.kind != "track" or not i.position
                    or i.position > len(playlist.tracks) or playlist.tracks[i.position - 1] != i.id):
                return (Issue("snapshot", "remote", "incomplete"),)
        elif i.id not in getattr(snapshot, i.kind + "s"):
            return (Issue("snapshot", "remote", "incomplete"),)
    return ()
