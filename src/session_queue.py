"""Display-only rows for the host. Rust owns transport, order and commit."""
from dataclasses import dataclass
import heapq
import re
import secrets


_REPEAT = ("off", "one", "all")
_CONTEXT = ("playlist", "album", "track", "mix", "artist", "tidal_radio_artist",
            "tidal_radio_track", "search", "home", "mysongs", "myalbums")
_FIELDS = {"tracks", "context_type", "context_id", "context_title", "start_index", "shuffle", "repeat"}
_RESTORE = _FIELDS | {"expected_queue_version", "position", "visible_order"}
_ROW = {"id", "source", "title", "artist", "artist_id", "artists", "album_id", "duration",
        "quality", "cover", "_srova_display_start_index", "_srova_context_direct_start",
        "playable", "available", "unavailable"}


def explicit_albums(rows):
    return {row["id"]: row["album_id"] for row in rows if row.get("album_id")}


def known_sources(remote, albums=None):
    """Current owner-thread RAM leases only. Never cache them in queue rows."""
    if not remote.host or not remote._io.authorized():
        return {}
    cache = remote._io.cache
    with cache.state_lock:
        sources = [cache.previous_audio, cache.active_audio]
    known = {str(audio.selection[0]): audio
             for audio in (*remote._control.source_metadata(), *sources)
             if audio and audio.authorized(remote._io.backend)}
    # A previous lease can outlive its row. An explicit album on any
    # occurrence rules out a conflicting source for the entire ID.
    if albums:
        for tid in known.keys() & albums.keys():
            album = display_id(getattr(known[tid].track, "album", None))
            if album and album != albums[tid]:
                del known[tid]
    return known


def display_id(obj):
    value = str(getattr(obj, "id", ""))
    return value if re.fullmatch("[1-9][0-9]{0,18}", value) else None


def display_metadata(audio):
    """Only SDK objects from the owner's RAM leases can provide display data."""
    track = audio.track
    artist, album = getattr(track, "artist", None), getattr(track, "album", None)
    result = {}
    for field, obj, key in (("title", track, "name"), ("artist", artist, "name"),
                            ("album", album, "name")):
        value = getattr(obj, key, None)
        if isinstance(value, str):
            result[field] = value
    for name, obj in (("artist_id", artist), ("album_id", album)):
        if value := display_id(obj):
            result[name] = value
    cover = getattr(album, "cover", None)
    if isinstance(cover, str) and re.fullmatch(r"[a-zA-Z0-9-]{1,128}", cover):
        result["cover"] = "https://resources.tidal.com/images/" + cover.replace("-", "/") + "/320x320.jpg"
    return result


def fill_display(row, fields):
    for key, value in fields.items():
        if not row.get(key):
            row[key] = value


def _id_rows(queue, count):
    """Rebuild a canonical prefix from native rows in visible order."""
    rows = [None] * count
    for i, row in zip(queue["visible_order"], queue["rows"]):
        if i < count:
            rows[i] = dict(id=str(row["track_id"]), source="tidal")
    return rows


def _text(value):
    if (not isinstance(value, str) or len(value) > 2048 or
            re.search(r"[\x00-\x1f\x7f\ud800-\udfff]|://|<[!/?a-zA-Z]", value)):
        raise ValueError
    return value


def _id(value):
    if type(value) not in (int, str) or not re.fullmatch("[1-9][0-9]{0,18}", str(value)):
        raise ValueError
    return str(value)


def _row(item):
    if (not isinstance(item, dict) or item.keys() - _ROW or item.get("source", "tidal") != "tidal"
            or any(type(item[k]) is not bool for k in ("playable", "available", "unavailable") if k in item)):
        raise ValueError
    duration, cover = item.get("duration", 0), item.get("cover", "")
    if (type(duration) not in (float, int) or not 0 <= duration <= 2**31
            or not isinstance(cover, str) or (cover and not re.fullmatch(
                r"https://resources\.tidal\.com/images/[a-zA-Z0-9_/-]{1,512}\.(?:jpe?g|png|webp)", cover))):
        raise ValueError
    # The catalogue can supply a null quality badge. No arbitrary nested
    # objects, media locators, or claims of authorization are retained.
    quality = item.get("quality")
    row = dict(id=_id(item["id"]), source="tidal", duration=duration, cover=cover,
               title=_text(item.get("title", "")), artist=_text(item.get("artist", "")),
               quality=_text(quality) if quality is not None else "")
    if not item.get("playable", True) or not item.get("available", True) or item.get("unavailable"):
        row["playable"] = False
    for key in ("artist_id", "album_id"):
        if key in item:
            row[key] = "" if item[key] == "" else _id(item[key])
    if "artists" in item:
        artists = item["artists"]
        if not isinstance(artists, list) or len(artists) > 256:
            raise ValueError
        row["artists"] = []
        for artist in artists:
            if not isinstance(artist, dict) or artist.keys() != {"id", "name"}:
                raise ValueError
            row["artists"].append(dict(id=_id(artist["id"]), name=_text(artist["name"])))
    if "_srova_context_direct_start" in item:
        marker = item["_srova_context_direct_start"]
        if type(marker) is not bool:
            raise ValueError
        row["_srova_context_direct_start"] = marker
    if "_srova_display_start_index" in item:
        index = item["_srova_display_start_index"]
        if type(index) is not int or not 0 <= index < 65536:
            raise ValueError
        row["_srova_display_start_index"] = index
    return row


def parse_rows(items, *, original=False):
    if not isinstance(items, list) or not 0 < len(items) <= 65536:
        raise ValueError
    rows = []
    ranks = {}
    albums = {}
    availability = {}
    for item in items:
        if original and isinstance(item, dict) and "occurrence" in item:
            item = item.copy()
            occurrence = item.pop("occurrence")
            if type(occurrence) is not int:
                raise ValueError
        else:
            occurrence = None
        row = _row(item)
        tid = row["id"]
        playable = row.get("playable", True)
        if availability.setdefault(tid, playable) != playable:
            raise ValueError
        ranks[tid] = ranks.get(tid, 0) + 1
        if occurrence is not None and occurrence != ranks[tid]:
            raise ValueError
        album = row.get("album_id")
        if album and albums.setdefault(tid, album) != album:
            raise ValueError
        rows.append(row)
    return rows


def shuffle_order(rows, start=0):
    """Keep the played prefix and both boundaries of the repeat-all loop."""
    playable = [i for i, row in enumerate(rows) if row.get("playable", True)]
    if len(playable) < len(rows):
        # Disabled positions stay visible but cannot separate audible tracks.
        order = list(range(len(rows)))
        audible = shuffle_order([rows[i] for i in playable], sum(i < start for i in playable))
        for slot, index in zip(playable, audible):
            order[slot] = playable[index]
        return order
    rng = secrets.SystemRandom()
    future = list(range(start, len(rows)))
    rng.shuffle(future)
    order = list(range(start)) + future
    if not future or not all(row.get("album_id") for row in rows):
        return order
    albums = [row["album_id"] for row in rows]
    if (all(albums[index] != albums[order[i - 1]] for i, index in enumerate(order))
            or any(albums[i] == albums[i - 1] for i in range(1, start))):
        return order
    # A full collection shuffle may start anywhere on a valid cycle.
    result = order[:max(start, 1)]
    right = albums[result[0]]
    groups = {}
    for index in order[len(result):]:
        groups.setdefault(albums[index], []).append(index)
    # The largest remaining album needs the most separators. Break ties
    # in favour of the album that cannot be last, then by shuffled order.
    heap = [(-len(group), album != right, rank, album)
            for rank, (album, group) in enumerate(groups.items())]
    heapq.heapify(heap)
    while heap:
        held = None
        if heap[0][-1] == albums[result[-1]]:
            held = heapq.heappop(heap)
            if not heap:
                return order  # Separation impossible. Keep the random tail.
        count, tie, rank, album = heapq.heappop(heap)
        result.append(groups[album].pop())
        if count < -1:
            heapq.heappush(heap, (count + 1, tie, rank, album))
        if held:
            heapq.heappush(heap, held)
    return result if albums[result[-1]] != right else order


@dataclass
class Selection:
    context: dict
    rows: list
    index: int
    order: list
    shuffle: bool
    repeat: str | None
    position_us: int
    expected_version: str | None
    paused: bool = False

    def arguments(self, repeat):
        return (self.index, _REPEAT.index(self.repeat or repeat), int(self.shuffle),
                self.position_us, len(self.rows), *(int(t["id"]) for t in self.rows), *self.order,
                *(int(t.get("playable", True)) for t in self.rows))


def parse_selection(data, *, restore=False):
    """Validate before posting to GLib. Only integers cross the session ABI."""
    if restore:
        if data.keys() - {"paused"} != _RESTORE or data.get("paused", True) is not True:
            raise ValueError
    elif (data.keys() - (_FIELDS | {"expected_queue_version", "source", "prepared_only", "preserve_manual"})
          or data.get("source", "tidal") != "tidal" or data.get("prepared_only", False) is not False
          or data.get("preserve_manual", False) is not False):
        raise ValueError
    expected = data.get("expected_queue_version")
    if "expected_queue_version" in data and (not isinstance(expected, str)
            or not re.fullmatch("[a-zA-Z0-9_.:-]{1,256}", expected)):
        raise ValueError
    rows = parse_rows(data["tracks"], original=restore)
    size = len(rows)
    index, shuffle, repeat = data.get("start_index", 0), data.get("shuffle", False), data.get("repeat")
    if (type(index) is not int or not 0 <= index < size or type(shuffle) is not bool
            or ("repeat" in data and repeat not in _REPEAT)):
        raise ValueError
    kind = data.get("context_type", "track")
    key = data.get("context_id", rows[index]["id"] if kind == "track" else "")
    if (kind not in _CONTEXT or type(key) not in (str, int)
            or not re.fullmatch("[a-zA-Z0-9_-]{0,256}", str(key))
            or (not key and kind in ("album", "playlist", "mix", "track"))):
        raise ValueError
    context = dict(context_type=kind, context_id=str(key), context_title=_text(data.get("context_title", "")))
    natural = list(range(size))
    position = 0
    if restore:
        order = data["visible_order"]
        if (not isinstance(order, list) or len(order) != size or any(type(i) is not int for i in order)
                or sorted(order) != natural or (not shuffle and order != natural)):
            raise ValueError
        position = data["position"]
        duration = rows[order[index]]["duration"]
        # SDK durations can truncate to whole seconds. PCM is authoritative.
        if (type(position) not in (int, float) or not 0 <= position < 2**31
                or (duration and position >= duration + 1)):
            raise ValueError
    else:
        order = shuffle_order(rows) if shuffle else natural
    if not rows[order[index]].get("playable", True):
        if restore or not shuffle:
            raise ValueError
        # Keep the requested visible cursor and the shuffled loop intact.
        offset = next((i for i in range(1, size)
                       if rows[order[(index + i) % size]].get("playable", True)), None)
        if offset is None:
            raise ValueError
        order = order[offset:] + order[:offset]
    return Selection(context, rows, index, order, shuffle, repeat, round(position * 1_000_000), expected,
                     paused=data.get("paused", False))


class QueueDisplay:
    def pending_rows(self, pending):
        """Visible proposal only. Duplicate ranks follow Rust's original order."""
        if not self.staged or self.staged[0] != pending["version"]:
            return
        selection = self.staged[1]
        cursor = pending["cursor"]
        if not 0 <= cursor < len(selection.order):
            return
        ranks, original = {}, []
        for row in selection.rows:
            tid = row["id"]
            ranks[tid] = ranks.get(tid, 0) + 1
            original.append(dict(row, occurrence=ranks[tid]))
        selected = original[selection.order[cursor]]
        if selected["id"] == str(pending["track_id"]) and selected["occurrence"] == pending["occurrence"]:
            return [original[i] for i in selection.order]

    def pending_display(self, pending, known):
        # The committed cursor is intentionally unchanged until load succeeds.
        # Resolve the exact occurrence in the proposed visible order instead.
        version, index = pending["version"], pending["cursor"]
        if self.staged and self.staged[0] == version:
            selection = self.staged[1]
            rows, order = selection.rows, selection.order
        elif version == self.version:
            rows, order = self.rows, self.order
        else:
            return {}, known
        if order and 0 <= index < len(order) and 0 <= order[index] < len(rows):
            row = rows[order[index]]
            if row["id"] == str(pending["track_id"]):
                # Only a source with an album can conflict. If this occurrence
                # omits its album, stop at the first explicit one for this ID.
                if source_album := known.get("album_id"):
                    album = row.get("album_id") or next((
                        other["album_id"] for other in rows
                        if other["id"] == row["id"] and other.get("album_id")), None)
                    if album and album != source_album:
                        known = {}
                return row, known
        return {}, known

    """Stage metadata against the proposed Rust queue revision, never a track ID."""
    def __init__(self):
        self.staged = None
        self.version = None
        self.order = []
        self.context = {}
        self.rows = []

    def can_append(self, rows, remote, queue):
        if self.enables_disabled(rows):
            return False
        albums = explicit_albums(self.rows)
        supplied = {}
        for row in rows:
            album = row.get("album_id")
            if album and supplied.setdefault(row["id"], album) != album:
                return False
        if any(tid in albums and albums[tid] != album for tid, album in supplied.items()):
            return False
        if not self.context and supplied:
            # ID-only queues also show metadata from live leases. Only a
            # currently queued occurrence can constrain an appended album.
            conflicts = {tid for tid, audio in known_sources(remote, albums).items()
                         if tid in supplied and (album := display_id(getattr(audio.track, "album", None)))
                         and supplied[tid] != album}
            if conflicts and any(str(row["track_id"]) in conflicts for row in queue["rows"]):
                return False
        return True

    def enables_disabled(self, rows):
        """Untrusted queue edits cannot refresh catalogue eligibility."""
        disabled = {row["id"] for row in self.rows if not row.get("playable", True)}
        if self.staged:
            disabled.update(row["id"] for row in self.staged[1].rows if not row.get("playable", True))
        return any(row["id"] in disabled and row.get("playable", True) for row in rows)

    def prefetch_fields(self, remote, prefetch):
        """Copy only display values the ready spare currently supplies to ID-only rows."""
        if self.context or not prefetch or not prefetch["ready"]:
            return None
        lease = remote._control._encoded.get(prefetch["object"])
        tid = str(prefetch["track_id"])
        if not lease or known_sources(remote, explicit_albums(self.rows)).get(tid) is not lease.audio:
            return None
        # A PCM hit may share the active or previous source. Its display
        # remains live and must expire with that source.
        cache = remote._io.cache
        with cache.state_lock:
            if lease.audio is cache.active_audio or lease.audio is cache.previous_audio:
                return None
        return display_metadata(lease.audio)

    def keep_displaced(self, queue, tid, fields):
        # Merge into the old occurrences before accepted() applies the edit.
        if self.version is None:
            self.rows = _id_rows(queue, len(queue["rows"]))
            self.version = queue["version"]
        for row in self.rows:
            if row["id"] == tid:
                fill_display(row, fields)

    def accepted(self, action, args, snapshot, *, selection=None, append=None):
        pending, queue = snapshot["pending"], snapshot["queue"]
        if selection:
            self.staged = pending["version"], selection
        if ((self.version is not None or action in ("append", "insert_next"))
                and queue and queue["version"] != self.version
                and action in ("set_repeat", "shuffle", "remove", "reorder", "append", "insert_next")):
            if action == "remove":
                del self.rows[self.order[args[0]]]
            elif action == "reorder":
                visible = [self.rows[i] for i in self.order]
                visible.insert(args[1], visible.pop(args[0]))
                self.rows = visible
            elif action == "insert_next":
                # The visible order becomes canonical, as for a manual move.
                at = queue["cursor"] + 1
                if self.version is None:
                    self.rows = [dict(id=str(row["track_id"]), source="tidal") for row in queue["rows"]]
                    self.rows[at:at + len(args)] = append
                else:
                    self.rows = [self.rows[i] for i in self.order]
                    self.rows[at:at] = append
            elif action == "append":
                if self.version is None:
                    self.rows = _id_rows(queue, len(queue["rows"]) - len(args))
                self.rows.extend(append or [dict(id=str(i), source="tidal") for i in args])
            self.version = queue["version"]
        self.sync(snapshot)

    def sync(self, state):
        queue, pending = state["queue"], state["pending"]
        version = queue["version"] if queue else None
        if self.staged:
            proposed, selection = self.staged
            if version == proposed:
                self.version = version
                self.context, self.rows = selection.context, selection.rows.copy()
            if not pending or pending["version"] != proposed:
                self.staged = None
        if self.version != version:
            self.version, self.context, self.rows = None, {}, []
        self.order = queue.get("visible_order") if queue else []
