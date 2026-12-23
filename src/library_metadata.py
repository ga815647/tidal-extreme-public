"""Sanitize provider metadata and retain only labels for visible collection rows."""

import re
from datetime import datetime

from backend.tidal import TidalBackend
from library_snapshot import Issue, Snapshot, _FAVORITES, valid_display_text


def _metadata(value, *, title=False):
    """Jobs and binding are JSON metadata, never SDK objects or transport data."""
    if title and not isinstance(value, str):
        raise ValueError("Invalid library title")
    if isinstance(value, dict):
        playlist = {"key", "name", "tracks"} <= value.keys()
        for key, item in value.items():
            if not isinstance(key, str) or key.lower().replace("_", "").replace("-", "") in (
                    "token", "accesstoken", "refreshtoken", "password", "authorization", "secret",
                    "credential", "credentials", "cookie", "url", "streamurl", "playbackurl"):
                raise ValueError("Invalid library metadata")
            _metadata(item, title=playlist and key == "name")
    elif isinstance(value, (tuple, list)):
        for item in value:
            _metadata(item)
    elif isinstance(value, str):
        value.encode("utf-8")
        # Titles can contain punctuation such as "Night :// Rain". A real
        # playback location is never acceptable, including in a title.
        if "://" in value and (not title or any(scheme in value.lower() for scheme in (
                "https://", "http://", "file://", "tidal://", "rtsp://", "ftp://"))):
            raise ValueError("Invalid library metadata")


def storable_snapshot(snapshot):
    """Reject unsafe provider text before it reaches a preview or shared evidence."""
    try:
        for playlist in snapshot.playlists:
            _metadata(playlist.name, title=True)
            _metadata(playlist.revision)
    except ValueError:
        return Snapshot(source="tidal", issues=(Issue("snapshot", "remote", "unsupported_metadata"),))
    return snapshot


def _display_id(kind, item):
    if kind == "playlist":
        return re.fullmatch("[a-zA-Z0-9_-]{1,128}", item)
    return kind in ("track", "album", "artist") and re.fullmatch("[1-9][0-9]{0,18}", item)


def _display_fields(kind, value):
    if not isinstance(value, dict):
        return {}
    fields = {}
    image_fields = ("cover_id", "wide_id") if kind == "playlist" else ("cover_id",)
    for name in image_fields:
        image_id = value.get(name)
        if isinstance(image_id, str) and len(image_id) == 36 and TidalBackend.catalog_image_id(image_id):
            fields[name] = image_id.lower()
    if kind == "playlist":
        return fields
    fields.update({name: text.strip() for name in ("title", "artist")
                   if valid_display_text(text := value.get(name)) and len(text) <= 512})
    if kind in ("album", "track") and value.get("quality") in ("CD", "HI-RES"):
        fields["quality"] = value["quality"]
    if kind == "track":
        for name in ("artist_id", "album_id"):
            item = value.get(name)
            if isinstance(item, str) and re.fullmatch("[1-9][0-9]{0,18}", item):
                fields[name] = item
        duration = value.get("duration")
        if type(duration) is int and 0 < duration <= 2**31:
            fields["duration"] = duration
    return fields


def _sort_fields(kind, raw):
    if not isinstance(raw, dict):
        return {}
    fields = {}
    if kind == "track" and valid_display_text(title := raw.get("album")) and len(title) <= 512:
        fields["album"] = title.strip()
    dates = {"album": ("release_date",), "playlist": ("last_updated",)}
    for key in ("added_at", *dates.get(kind, ())):
        value = raw.get(key)
        if not isinstance(value, str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                r"(?:[.][0-9]{1,9})?(?:Z|[+-][0-9]{2}:?[0-5][0-9]))?", value):
            continue
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        fields[key] = value
    return fields


def display_for(source, labels, previous):
    """Keep known display fields only while the corresponding provider ID is present."""
    keys = {(name[:-1], item) for name in _FAVORITES for item in getattr(source, name)}
    keys.update(("track", item) for p in source.playlists for item in p.tracks)
    keys.update(("playlist", p.uuid) for p in source.playlists if p.uuid)
    labels = labels if isinstance(labels, dict) else {}
    result = {}
    for key in keys:
        if not _display_id(*key):
            continue
        raw = labels.get(key)
        fields = _display_fields(key[0], raw)
        # Square and wide artwork are variants of one playlist image. Use
        # the previous pair only when this read provided no valid variant.
        if key in previous and not (key[0] == "playlist" and fields):
            fields = {**_display_fields(key[0], previous[key]), **fields}
            if isinstance(raw, dict) and "quality" in raw and raw["quality"] is None:
                fields.pop("quality", None)
        # Sorting describes this read only. Never inherit an old membership date.
        fields.update(_sort_fields(key[0], raw))
        if fields:
            result[key] = fields
    return result
