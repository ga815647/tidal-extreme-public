from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
import logging
import sys
import os
import json
from hashlib import blake2s
from math import isfinite
import socket
from select import select
from selectors import DefaultSelector, EVENT_READ
import threading
import time
import re
import random
import subprocess
import uuid
import unicodedata
import signal
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_src_dir = os.path.dirname(os.path.abspath(__file__))
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

from gi.repository import GLib

import headless_catalog
import headless_playlists
import headless_search
import headless_settings
import headless_shelves
import tidal_memory
import maintenance_pause
from tidal_ram_start import record_phase, start_after_warm_download
from tidal_steady_freeze import SteadyPlaybackFreeze
from core.logging import setup_logging
from core.constants import PlayMode, AudioLatency, AlsaMmapRealtimePriority
from app import app_init_runtime
from backend.tidal import TidalBackend
from services import usb_urb_settings as usb_urb_settings
from services.dac_availability import DacAvailabilityWatch
from services.playback_status_events import PlaybackStatusEvents
from version_info import read_version_payload
from update_info import read_update_payload

logger = logging.getLogger(__name__)


_tidal_ram = tidal_memory.MemoryCache()
_MAINTENANCE_PAUSE = maintenance_pause.PauseWindow()
_playback_status_events = PlaybackStatusEvents()


def _publish_tidal_playback_change(reason, *, seek=False, **fields):
    cursor = _playback_status_events.publish(reason, seek=seek, **fields)
    if reason in ("track-committed", "resume"):
        _dac_availability_watch.request_proof()
    return cursor

APP_INSTANCE = None
HTTP_PORT    = 8081
HTTP_HOST    = "0.0.0.0"

_APP_ROOT = os.path.abspath(os.path.join(_src_dir, os.pardir))
_SROVA_STATE_DIR = os.environ.get("SROVA_STATE_DIR", "/var/lib/srova")
_SROVA_ENV_FILE = os.environ.get("SROVA_ENV_FILE", os.path.join(_SROVA_STATE_DIR, "srova.env"))
_SROVA_LEGACY_ENV_FILE = os.path.join(_APP_ROOT, "srova.env")
_SROVA_SERVICE_NAME = os.environ.get("SROVA_SERVICE_NAME", "srova.service")
_SROVA_LAN_ADDRESS_ENV = "SROVA_LAN_ADDRESS"
_SROVA_RESTART_REQUIRED = False
_SROVA_PENDING_PORT = None
_SROVA_PROCESS_STARTED_AT = time.time()
_SROVA_RESTART_EXIT_CODE = 75
_SROVA_RESTART_LOCK = threading.Lock()
_SROVA_RESTART_SCHEDULED = False

# ALSA output configuration -- overridden by --alsa-driver / --alsa-device CLI args.
# Pi 4 (Fosi ZD3):  ALSA     / hw:0,0
# Pi 5 (FiiO QX13): alsa_mmap / hw:0,0
ALSA_DRIVER = "alsa_mmap"
ALSA_DEVICE = "hw:0,0"
ALSA_DAC_NAME = ""
_AUDIO_OUTPUT_SELECTED = False

_AUDIO_OUTPUT_FILE = os.path.join(
    os.path.expanduser("~"), ".config", "hiresti", "audio_output.json"
)
_AUDIO_OUTPUT_LOCK = threading.Lock()
_AUDIO_PREFERENCE_WRITE_LOCK = threading.Lock()
_AUDIO_OUTPUT_RERESOLVE_SOURCE = 0
_AUDIO_OUTPUT_RERESOLVE_FAST_MS = 1000
_AUDIO_OUTPUT_RERESOLVE_SLOW_MS = 10000
_AUDIO_OUTPUT_RERESOLVE_FAST_ATTEMPTS = 30
_VALID_ALSA_DRIVERS = ("ALSA", "alsa_mmap")
_DAC_NOT_DETECTED_ERROR = "dac_not_detected"
_DAC_NOT_DETECTED_MESSAGE = "DAC not detected. Please connect or switch on your DAC before playback."
_NATIVE_PLAYBACK_BLOCKED = "native_playback_blocked"
_OTHER_AUDIO_OUTPUT_WARNING_VERSION = 1
_AUDIO_SYS_ROOT = Path("/sys")
_AUDIO_PROC_ROOT = Path("/proc/asound")
_AUDIO_UDEV_DATA_ROOT = Path("/run/udev/data")
_DAC_SOUND_ROOT = Path("/dev/snd")
_DAC_OBSERVER_LOCK = threading.Lock()
_DAC_OUTPUT_OBSERVER = None
_DAC_PROOF_LOCK = threading.Lock()
_DAC_PUBLISHED_PROOF = None
_RECOMMENDED_AUDIO_HAT_TOKENS = (
    "alloboss",
    "allodigione",
    "allokatana",
    "allopiano",
    "allorevolution",
    "audioinjector",
    "audiophonics",
    "bossdac",
    "fe-pi-audio",
    "hifiberry",
    "i-sabre",
    "interludeaudio",
    "iqaudio",
    "justboom",
    "pianodac",
    "pisound",
    "respeaker",
    "rpi-codeczero",
    "rpi-dac",
    "rpi-digiamp",
    "sndrpiallo",
    "sndrpihifiberry",
    "sndrpiiqaudio",
    "sndrpijustboom",
)

PLAY_QUEUE = []
QUEUE_INDEX = 0

LAST_STATE = None
LAST_STATE_TIME = 0

CURRENT_STREAM_INFO = {
    "sample_rate": None,
    "bit_depth":   None,
    "codec":       None
}

# Stores enough context for other devices to restore the player bar on load
PLAYBACK_START_TIME = None   # wall-clock time when current track started
IDLE_RELEASE_TIMER  = None   # timer thread to release DAC after pause inactivity
PAUSED_PLAYBACK_POSITION = 0.0
PAUSED_PLAYBACK_TRACK_ID = None
TIDAL_DEFERRED_SEEK_ID = None
PAUSED_PIPELINE_RELEASED = False
QUEUE_AUTO_ADVANCE_ARMED_KEY = ""
QUEUE_AUTO_ADVANCE_DISARMED_BY_USER = False

CURRENT_CONTEXT = {
    "track_id":    None,
    "title":       None,
    "artist":      None,
    "artist_id":   None,
    "cover":       None,
    "duration":    0,
    "album":       None,
    "album_id":    None,
    "context_title": None,
    "context_type":  None,
    "context_id":    None
}

REPEAT_MODE = "off"
SHUFFLE_ON  = False
ORIGINAL_QUEUE = []
_TIDAL_NATIVE_TRACK_ID = re.compile(r"[1-9][0-9]*")

_ONLINE_STATE_LOCK = threading.Lock()
_ONLINE_STATE = {
    "online": True,
    "checked_at": 0.0,
    "method": "tcp_connect",
    "target": "",
    "confidence": "unknown",
    "error": "",
}
_ONLINE_STATE_TTL = 10.0
_ONLINE_STATE_TCP_TARGETS = (("1.1.1.1", 53), ("8.8.8.8", 53), ("9.9.9.9", 53))
_ONLINE_STATE_TCP_TIMEOUT = 0.75

# Track metadata cache: str(track_id) -> {id,title,artist,cover,duration,quality}
# Populated by POST queue endpoints; used by GET /tidal/queue and persisted to disk.
PLAY_QUEUE_META_CACHE = {}

# Protects queue globals from concurrent mutation by HTTP handler threads.
_QUEUE_LOCK = threading.Lock()
_QUEUE_REORDER_REVISION = 0
_TIDAL_CURSOR_PUBLICATION_LOCK = threading.Lock()
_TIDAL_CURSOR_PUBLICATION_REVISION = 0

# TIDAL track and stream URL resolution performs network I/O. Keep that work
# away from the GLib main loop and use a generation token so a late result
# cannot override a newer playback, pause, stop, or source-selection request.
_TIDAL_STREAM_RESOLUTION_LOCK = threading.Lock()
_TIDAL_STREAM_RESOLUTION_GENERATION = 0
_TIDAL_STREAM_RESOLUTION_PENDING = None

def _begin_tidal_stream_resolution(index, track_id):
    global _TIDAL_STREAM_RESOLUTION_GENERATION
    global _TIDAL_STREAM_RESOLUTION_PENDING

    expected_index = int(index)
    expected_track_id = str(track_id)
    with _TIDAL_STREAM_RESOLUTION_LOCK:
        _TIDAL_STREAM_RESOLUTION_GENERATION += 1
        token = _TIDAL_STREAM_RESOLUTION_GENERATION
        _TIDAL_STREAM_RESOLUTION_PENDING = (
            token,
            expected_index,
            expected_track_id,
        )
    return token


def _invalidate_tidal_stream_resolution(reason, *, replacement_target=None, preserve_preparation=False):
    global _TIDAL_STREAM_RESOLUTION_GENERATION
    global _TIDAL_STREAM_RESOLUTION_PENDING

    _cancel_tidal_eos_watchdog()
    with _TIDAL_STREAM_RESOLUTION_LOCK:
        had_pending = _TIDAL_STREAM_RESOLUTION_PENDING is not None
        _TIDAL_STREAM_RESOLUTION_GENERATION += 1
        _TIDAL_STREAM_RESOLUTION_PENDING = None

    replacement = None
    if replacement_target is not None:
        replacement = _tidal_ram.begin_preparation(*replacement_target, defer_queue_index=True)
    elif not preserve_preparation:
        _tidal_ram.cancel_preparation()
    if had_pending:
        logger.info(
            "Pending TIDAL stream resolution invalidated: %s",
            reason,
        )
    return replacement


def _tidal_stream_resolution_matches(
    token,
    expected_index,
    expected_track_id,
    consume=False,
):
    global _TIDAL_STREAM_RESOLUTION_PENDING

    expected = (
        int(token),
        int(expected_index),
        str(expected_track_id),
    )

    with _TIDAL_STREAM_RESOLUTION_LOCK:
        if _TIDAL_STREAM_RESOLUTION_PENDING != expected:
            return False

        with _QUEUE_LOCK:
            queue_matches = (
                0 <= expected[1] < len(PLAY_QUEUE)
                and QUEUE_INDEX == expected[1]
                and str(PLAY_QUEUE[expected[1]]) == expected[2]
            )
            request = _tidal_ram.preparation
            if request and request.token == expected[0]:
                queue_matches = any(str(track_id) == expected[2] for track_id in PLAY_QUEUE)

        if not queue_matches or consume:
            _TIDAL_STREAM_RESOLUTION_PENDING = None

        return queue_matches

# Persistence file in XDG data home.
_QUEUE_FILE = os.path.join(
    os.path.expanduser("~"), ".local", "share", "hiresti", "hiresti_queue.json"
)

_APP_SETTINGS_FILE = os.path.join(
    os.path.expanduser("~"), ".config", "hiresti", "srova_settings.json"
)
_APP_SETTINGS_LOCK = threading.Lock()
_TIDAL_STORAGE_LOCK = threading.Lock()
_APP_SETTINGS = {
    "recommended_audio_outputs_only": True,
    "other_audio_outputs_warning_version": 0,
    "other_audio_outputs_acknowledged_at": 0,
}

# Older distributions wrote these values into the shared settings file.
_RETIRED_SETTING_KEYS = frozenset({
    "tidal_infinite_play", "tidal_infinite_play_mode", "infinite_play_provider",
    "automix_provider", "playlist_maintenance_provider", "show_tidal_radio",
    "show_qobuz_radio", "spotify_device_name", "spotify_enabled",
})
_RETIRED_HTTP_ROUTES = (
    "/api/automix", "/api/settings/automix", "/api/settings/infinite-play",
    "/api/settings/tidal-infinite-play", "/api/infinite-play",
    "/api/tidal/infinite-play", "/scrobble", "/meta/now",
    "/qobuz", "/api/spotify", "/api/radio", "/api/local/library",
)

# Stores the OAuth future between /login/start and /login/poll
_OAUTH_FUTURE = None
_OAUTH_LOCK   = threading.Lock()


# =========================================================================
# In-memory TTL cache
# =========================================================================

_CACHE      = {}
_CACHE_LOCK = threading.Lock()
_CATALOG_DETAIL_PREFIXES = ("search:", "artist:", "artist_discog:", "album:", "playlist:", "mix:")
_CATALOG_DETAIL_LIMIT = 64
_PLAYLIST_CATALOG_READS = {}

_TIDAL_LIBRARY_CACHE_RESOURCES = (
    "home", "hires", "featured", "mysongs", "myalbums", "myplaylists",
    "explore-categories", "explore-category", "explore-playlists",
)
_TIDAL_LIBRARY_CACHE_GENERATIONS = {
    resource: 0 for resource in _TIDAL_LIBRARY_CACHE_RESOURCES
}
_TIDAL_LIBRARY_CACHE_INFLIGHT = {}
_TIDAL_LIBRARY_CACHE_ACCOUNT_UNSET = object()
_TIDAL_LIBRARY_CACHE_ACCOUNT = _TIDAL_LIBRARY_CACHE_ACCOUNT_UNSET
_TIDAL_LIBRARY_CACHE_NO_PUBLISH = object()
_TIDAL_LIBRARY_ACCOUNT_KEY = uuid.uuid4().bytes
_TIDAL_LIBRARY_WAIT_SECONDS = 30.0

TTL_HOME      = 120
TTL_TRACKS    = 300
TTL_SEARCH    = 60
TTL_PLAYLISTS = 120
TTL_EXPLORE_CATEGORIES = 6 * 60 * 60
TTL_FEATURED  = 600   # chart / new-releases data changes slowly

# Home-page sections the user has opted to hide (case-insensitive substring match).
_HOME_EXCLUDED_TITLES = (
    "spotlighted uploads",
    "albums you'll enjoy",
    "uploads for you",
    "because you listened to",
    "because you liked",
)

def _home_section_excluded(title):
    tl = str(title or "").strip().lower()
    for ex in _HOME_EXCLUDED_TITLES:
        if ex in tl:
            return True
    return False


def _cache_get_locked(key, now=None):
    entry = _CACHE.get(key)
    if entry is None:
        return None
    current_time = time.time() if now is None else float(now)
    if current_time - entry["ts"] > entry["ttl"]:
        del _CACHE[key]
        return None
    return entry["data"]


def cache_get(key):
    with _CACHE_LOCK:
        return _cache_get_locked(key)


@contextmanager
def _playlist_cache_read(key):
    """Register misses atomically with lookup. Never hold the lock during the SDK call."""
    with _CACHE_LOCK:
        cached = _cache_get_locked(key)
        removed = None
        if cached is None:
            token, removed = object(), []
            _PLAYLIST_CATALOG_READS[token] = (key, removed)
    try:
        yield cached, removed
    finally:
        if removed is not None:
            with _CACHE_LOCK:
                del _PLAYLIST_CATALOG_READS[token]


class _CatalogDeletion:
    """One deletion and one account/query. Shared only by reads already under way."""

    def __init__(self, playlist_id):
        self.playlist_id = playlist_id
        self.first = None
        self.pages = {}

    def affected(self, key, entry):
        """Check one pre-deletion page under _CACHE_LOCK and retire any proven shifts."""
        # The full SDK result includes top hits hidden by mobile projections.
        data = entry["data"]
        rows, top = data["playlists"], data.get("top_hit")
        offset = int(key.rsplit(":", 1)[1])
        hit = top and top["kind"] == "playlists" and str(top["item"]["id"]) == self.playlist_id
        position = 0 if hit else next((offset + i for i, row in enumerate(rows)
                                       if str(row["id"]) == self.playlist_id), None)
        if position is not None and (self.first is None or position < self.first):
            self.first = position
            # An older miss can be the first proof that this query shifted.
            # Never evict an answer that has since replaced the old page.
            for page, (end, old) in tuple(self.pages.items()):
                if end > position:
                    if _CACHE.get(page) is old:
                        del _CACHE[page]
                    del self.pages[page]
        end = offset + len(rows)
        if hit or (rows and self.first is not None and end > self.first):
            return True
        if rows and _CACHE.get(key, entry) is entry:
            self.pages[key] = end, entry
        return False


def cache_set(key, data, ttl, *, removed_playlists=None):
    with _CACHE_LOCK:
        now = time.time()
        entry = {"data": data, "ts": now, "ttl": ttl}
        if removed_playlists:
            # Detail and membership reads are retired outright. Catalog misses
            # can establish a shift for more than one deletion in this query.
            if removed_playlists[0] is None:
                return False
            affected = False
            for change in removed_playlists:
                affected |= change.affected(key, entry)
            if affected:
                return False
            # An unrelated result can answer its caller, but cannot replace a
            # newer search which already filled this key after the mutation.
            if key in _CACHE:
                return True
        # A new search string may never be requested again, so expiry-on-read
        # alone cannot reclaim it. Trim on insertion only, outside playback.
        if key.startswith(_CATALOG_DETAIL_PREFIXES) and len(_CACHE) >= _CATALOG_DETAIL_LIMIT:
            _CACHE.pop(key, None)
            keys = [k for k in _CACHE if k.startswith(_CATALOG_DETAIL_PREFIXES)]
            if len(keys) >= _CATALOG_DETAIL_LIMIT:
                live = [k for k in keys if _cache_get_locked(k, now) is not None]
                for oldest in live[:max(0, len(live) - _CATALOG_DETAIL_LIMIT + 1)]:
                    del _CACHE[oldest]
        _CACHE[key] = entry
        return True


def _invalidate_tidal_library_resource_locked(resource):
    prefix = resource + ":"
    for key in tuple(_CACHE):
        if key == resource or key.startswith(prefix):
            del _CACHE[key]
    generation = _TIDAL_LIBRARY_CACHE_GENERATIONS[resource]
    _TIDAL_LIBRARY_CACHE_GENERATIONS[resource] += 1
    for (key, work_generation), work in _TIDAL_LIBRARY_CACHE_INFLIGHT.items():
        if work_generation == generation and (key == resource or key.startswith(prefix)) and not work.done():
            work.set_result(_TIDAL_LIBRARY_CACHE_NO_PUBLISH)


def cache_invalidate(prefix=None):
    with _CACHE_LOCK:
        if prefix is None:
            _CACHE.clear()
        else:
            keys = [k for k in _CACHE if k.startswith(prefix)]
            for k in keys:
                del _CACHE[k]
        for resource in _TIDAL_LIBRARY_CACHE_RESOURCES:
            if prefix is None or resource.startswith(prefix):
                _invalidate_tidal_library_resource_locked(resource)


def invalidate_deleted_playlist(backend, playlist_id, *, membership_only=False):
    """Unfollowing retires membership only. Deletion also retires the catalog entry."""
    identity = _tidal_library_cache_account_identity(backend)
    collection = f"search:collection:{identity}:"
    catalog = f"search:catalog:{identity}:"
    detail = None
    if not membership_only:
        detail = f"playlist:{playlist_id}:{_tidal_library_account_marker(identity)}"
    queries = {}

    def deletion(key):
        # Only the two trailing fields are limit and offset. Queries may contain colons.
        query = key.rsplit(":", 2)[0]
        if query not in queries:
            queries[query] = _CatalogDeletion(playlist_id)
        return queries[query]

    with _CACHE_LOCK:
        if _TIDAL_LIBRARY_CACHE_ACCOUNT in (_TIDAL_LIBRARY_CACHE_ACCOUNT_UNSET, identity):
            _invalidate_tidal_library_resource_locked("myplaylists")
        for key, entry in tuple(_CACHE.items()):
            if key == detail or key.startswith(collection):
                del _CACHE[key]
            elif not membership_only and key.startswith(catalog) and deletion(key).affected(key, entry):
                del _CACHE[key]
        for key, changes in _PLAYLIST_CATALOG_READS.values():
            if key == detail or key.startswith(collection):
                changes[:] = [None]
            elif not membership_only and key.startswith(catalog):
                changes.append(deletion(key))


def _tidal_library_cache_account_identity(backend):
    user = getattr(backend, "user", None)
    session = getattr(backend, "session", None)
    if user is None:
        user = getattr(session, "user", None)
    user_id = getattr(user, "id", None)
    if user_id is not None and str(user_id).strip():
        return "user:" + str(user_id).strip()
    if getattr(session, "access_token", None):
        return "authenticated-session:" + str(id(session))
    return "logged-out"


def _tidal_library_account_marker(identity=None):
    if identity is None:
        backend = getattr(APP_INSTANCE, "backend", None)
        identity = _tidal_library_cache_account_identity(backend)
    if identity == "logged-out":
        return ""
    return blake2s(identity.encode("utf-8"), key=_TIDAL_LIBRARY_ACCOUNT_KEY, digest_size=16).hexdigest()


def _sync_tidal_library_cache_account_locked(account_identity):
    global _TIDAL_LIBRARY_CACHE_ACCOUNT
    if _TIDAL_LIBRARY_CACHE_ACCOUNT is _TIDAL_LIBRARY_CACHE_ACCOUNT_UNSET:
        _TIDAL_LIBRARY_CACHE_ACCOUNT = account_identity
        return False
    if _TIDAL_LIBRARY_CACHE_ACCOUNT == account_identity:
        return False
    _TIDAL_LIBRARY_CACHE_ACCOUNT = account_identity
    for resource in _TIDAL_LIBRARY_CACHE_RESOURCES:
        _invalidate_tidal_library_resource_locked(resource)
    return True


def _sync_tidal_library_cache_account(backend):
    """Supersede library work when the recovered/logged-in account changes."""
    with _CACHE_LOCK:
        return _sync_tidal_library_cache_account_locked(
            _tidal_library_cache_account_identity(backend)
        )


def _start_tidal_library_cache_worker(
    resource,
    fetch_result,
    *,
    ttl=TTL_PLAYLISTS,
    publish_empty=False,
    account_backend=None,
    wait=False,
    refresh=False,
    cache_key=None,
    expected_account=None,
    retain_ready_on_refresh=False,
):
    """Share a resource fill between readers, optionally waiting once for its result."""
    if resource not in _TIDAL_LIBRARY_CACHE_GENERATIONS:
        raise ValueError("unsupported TIDAL library cache resource")
    cache_key = resource if cache_key is None else cache_key
    with _CACHE_LOCK:
        account_identity = None
        if account_backend is not None:
            account_identity = _tidal_library_cache_account_identity(account_backend)
            if expected_account is not None and account_identity != expected_account:
                return _TIDAL_LIBRARY_CACHE_NO_PUBLISH
            _sync_tidal_library_cache_account_locked(account_identity)
            if wait and account_identity == "logged-out":
                return _TIDAL_LIBRARY_CACHE_NO_PUBLISH

        generation = _TIDAL_LIBRARY_CACHE_GENERATIONS[resource]
        work = _TIDAL_LIBRARY_CACHE_INFLIGHT.get((cache_key, generation))
        if refresh and work is None and not retain_ready_on_refresh:
            _invalidate_tidal_library_resource_locked(resource)
            generation = _TIDAL_LIBRARY_CACHE_GENERATIONS[resource]
        cached = None if refresh and retain_ready_on_refresh else _cache_get_locked(cache_key)
        if cached is not None:
            return cached if wait else False
        work_key = (cache_key, generation)
        started = work is None
        if started:
            work = Future()
            _TIDAL_LIBRARY_CACHE_INFLIGHT[work_key] = work

    def _is_current_locked():
        return (
            _TIDAL_LIBRARY_CACHE_GENERATIONS[resource] == generation
            and (
                account_backend is None
                or (
                    _TIDAL_LIBRARY_CACHE_ACCOUNT == account_identity
                    and _tidal_library_cache_account_identity(account_backend) == account_identity
                )
            )
        )

    def _finish_locked(result):
        if not work.done():
            work.set_result(result)
        del _TIDAL_LIBRARY_CACHE_INFLIGHT[work_key]

    def _run():
        result = _TIDAL_LIBRARY_CACHE_NO_PUBLISH
        try:
            result = fetch_result()
        except Exception as exc:
            logger.warning("%s cache worker failed: %s", resource, exc)
        finally:
            with _CACHE_LOCK:
                if (
                    result is _TIDAL_LIBRARY_CACHE_NO_PUBLISH
                    or (not publish_empty and not result)
                    or not _is_current_locked()
                ):
                    result = _TIDAL_LIBRARY_CACHE_NO_PUBLISH
                else:
                    _CACHE[cache_key] = {"data": result, "ts": time.time(), "ttl": ttl}
                _finish_locked(result)

    if started:
        worker = threading.Thread(
            target=_run, name="tidal-library-" + resource, daemon=True,
        )
        try:
            worker.start()
        except Exception:
            with _CACHE_LOCK:
                _finish_locked(_TIDAL_LIBRARY_CACHE_NO_PUBLISH)
            if not wait:
                raise
            logger.exception("Could not start %s cache worker", resource)

    if not wait:
        return started
    try:
        result = work.result(timeout=_TIDAL_LIBRARY_WAIT_SECONDS)
    except TimeoutError:
        return _TIDAL_LIBRARY_CACHE_NO_PUBLISH
    with _CACHE_LOCK:
        return result if _is_current_locked() else _TIDAL_LIBRARY_CACHE_NO_PUBLISH


def _tidal_explore_page_path(value):
    if not isinstance(value, str) or not value.strip().isprintable() or "\\" in value:
        return None
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return None
    path = parsed.path.removeprefix("/")
    if (
        parsed.scheme or parsed.netloc or parsed.params or parsed.fragment
        or not re.fullmatch(r"pages/[A-Za-z0-9_.~/-]+", path)
        or any(segment in ("", ".", "..") for segment in path.split("/"))
    ):
        return None
    return path + ("?" + parsed.query if parsed.query else "")


def _tidal_explore_index(backend, identity):
    categories = []
    seen = set()
    for item in backend.get_explore_categories():
        path = _tidal_explore_page_path(item.get("path"))
        group = item.get("group")
        label = str(item.get("label") or "").strip()
        if not path or not label or group not in ("genre", "mood") or (group, path) in seen:
            continue
        seen.add((group, path))
        key = blake2s(
            "\0".join((identity, group, path)).encode("utf-8"),
            key=_TIDAL_LIBRARY_ACCOUNT_KEY, digest_size=16,
        ).hexdigest()
        category = {"id": key, "label": label, "group": group}
        if image_url := TidalBackend.explore_link_image(item.get("image_url")):
            category["image_url"] = image_url
        categories.append({"category": category, "path": path})
    return categories


def cache_stats():
    with _CACHE_LOCK:
        now  = time.time()
        live = {k: round(v["ttl"] - (now - v["ts"]), 1)
                for k, v in _CACHE.items()
                if now - v["ts"] <= v["ttl"]}
        return {"entries": len(live), "keys": live}



# =========================================================================
# Network / remote access helpers
# =========================================================================

def _parse_env_file(path):
    data = {}
    try:
        if not os.path.exists(path):
            return data
        with open(path, "r") as f:
            for line in f:
                raw = line.strip()
                if not raw or raw.startswith("#") or "=" not in raw:
                    continue
                key, value = raw.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key:
                    data[key] = value
    except Exception as e:
        logger.warning("Could not read player environment file %s: %s", path, e)
    return data


def _srova_env_candidates():
    candidates = [_SROVA_ENV_FILE, _SROVA_LEGACY_ENV_FILE]
    seen = set()
    result = []
    for path in candidates:
        text = str(path or "").strip()
        if not text:
            continue
        real = os.path.abspath(text)
        if real in seen:
            continue
        seen.add(real)
        result.append(text)
    return result


def _load_srova_env_values():
    merged = {}
    for path in reversed(_srova_env_candidates()):
        if os.path.exists(path):
            merged.update(_parse_env_file(path))
    return merged


def _load_srova_env_port():
    env_port = str(os.environ.get("SROVA_PORT", "") or "").strip()
    file_port = str(_load_srova_env_values().get("SROVA_PORT", "") or "").strip()
    port_text = env_port or file_port
    if not port_text:
        return None
    try:
        port = int(port_text)
        return _validate_web_port(port)
    except Exception as e:
        logger.warning("Ignoring invalid SROVA_PORT value %r: %s", port_text, e)
        return None


def _load_srova_env_lan_address():
    env_lan = str(os.environ.get(_SROVA_LAN_ADDRESS_ENV, "") or "").strip()
    file_lan = str(_load_srova_env_values().get(_SROVA_LAN_ADDRESS_ENV, "") or "").strip()
    lan_address = env_lan or file_lan
    if not lan_address:
        return None
    try:
        return _validate_lan_address(lan_address)
    except Exception as e:
        logger.warning("Ignoring invalid %s value %r: %s", _SROVA_LAN_ADDRESS_ENV, lan_address, e)
        return None


def _validate_lan_address(address):
    value = str(address or "").strip()
    if not value:
        raise ValueError("LAN address is required.")
    if len(value) > 255:
        raise ValueError("LAN address is too long.")
    if re.search(r"\s", value):
        raise ValueError("LAN address cannot contain spaces.")
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or "/" in value or "?" in value or "#" in value:
        raise ValueError("Enter only the LAN address, without http://, port, or path.")
    return value


def _validate_web_port(port):
    try:
        value = int(port)
    except Exception:
        raise ValueError("Port must be a number.")
    if value < 1024 or value > 65535:
        raise ValueError("Port must be between 1024 and 65535.")
    return value


def _write_srova_env_port(port):
    port = _validate_web_port(port)
    env = _load_srova_env_values()
    env["SROVA_PORT"] = str(port)
    tmp = _SROVA_ENV_FILE + ".tmp"
    os.makedirs(os.path.dirname(_SROVA_ENV_FILE), exist_ok=True)
    ordered_keys = ["SROVA_PORT"] + sorted(k for k in env if k != "SROVA_PORT")
    with open(tmp, "w") as f:
        f.write("# TIDAL Extreme runtime environment\n")
        f.write("# Edited by the TIDAL Extreme Settings Remote Access section.\n")
        for key in ordered_keys:
            value = str(env.get(key, ""))
            f.write(f"{key}={value}\n")
    os.replace(tmp, _SROVA_ENV_FILE)
    return port


def _write_srova_remote_target(lan_address, port):
    lan_address = _validate_lan_address(lan_address)
    port = _validate_web_port(port)
    _write_srova_env_values({
        _SROVA_LAN_ADDRESS_ENV: lan_address,
        "SROVA_PORT": str(port),
    }, "Remote Access")
    return lan_address, port


def _write_srova_env_values(values, edited_by):
    env = _load_srova_env_values()
    for key, value in values.items():
        env[str(key)] = str(value)
    tmp = _SROVA_ENV_FILE + ".tmp"
    os.makedirs(os.path.dirname(_SROVA_ENV_FILE), exist_ok=True)
    preferred = [
        _SROVA_LAN_ADDRESS_ENV,
        "SROVA_PORT",
    ]
    ordered_keys = [k for k in preferred if k in env]
    ordered_keys.extend(sorted(k for k in env if k not in ordered_keys))
    with open(tmp, "w") as f:
        f.write("# TIDAL Extreme runtime environment\n")
        f.write("# Edited by the TIDAL Extreme Settings %s section.\n" % edited_by)
        for key in ordered_keys:
            value = str(env.get(key, ""))
            f.write(f"{key}={value}\n")
    os.replace(tmp, _SROVA_ENV_FILE)


def _get_lan_ip():
    candidates = []
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        candidates.append(host_ip)
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Documentation TEST-NET-2 address; no packet has to be sent.
            sock.connect(("198.51.100.1", 1))
            candidates.append(sock.getsockname()[0])
    except Exception:
        pass
    for ip in candidates:
        token = str(ip or "").strip()
        if not token or token.startswith("127."):
            continue
        return token
    return None


def _get_hostname_short():
    try:
        hostname = socket.gethostname()
    except Exception:
        return None
    token = str(hostname or "").strip().split(".", 1)[0].strip()
    return token or None


def _network_payload(port=None, restart_required=None):
    detected_lan_ip = _get_lan_ip()
    hostname_short = _get_hostname_short()
    saved_lan_address = _load_srova_env_lan_address()
    lan_address = saved_lan_address or detected_lan_ip or "127.0.0.1"
    active_port = int(port or HTTP_PORT)
    url = f"http://{lan_address}:{active_port}"
    return {
        "lan_ip": lan_address,
        "lan_address": lan_address,
        "lan_address_persisted": bool(saved_lan_address),
        "detected_lan_ip": detected_lan_ip or "Not detected",
        "lan_ip_detected": bool(saved_lan_address or detected_lan_ip),
        "hostname_short": hostname_short or "",
        "port": active_port,
        "url": url,
        "restart_supported": True,
        "restart_required": bool(_SROVA_RESTART_REQUIRED if restart_required is None else restart_required),
        "restart_method": "systemd",
        "service_name": _SROVA_SERVICE_NAME,
        "process_started_at": _SROVA_PROCESS_STARTED_AT,
        "env_file": _SROVA_ENV_FILE,
        "pending_port": _SROVA_PENDING_PORT,
    }


def _restart_srova_service_later(delay=0.35):
    """Exit deliberately so systemd Restart=on-failure starts a new process."""
    global _SROVA_RESTART_SCHEDULED

    with _SROVA_RESTART_LOCK:
        if _SROVA_RESTART_SCHEDULED:
            logger.info("Player restart is already scheduled")
            return False
        _SROVA_RESTART_SCHEDULED = True

    def _restart():
        try:
            logger.info(
                "Preparing controlled player restart with exit code %d",
                _SROVA_RESTART_EXIT_CODE,
            )

            try:
                _invalidate_tidal_stream_resolution("service-restart")
            except Exception as exc:
                logger.debug(
                    "Restart TIDAL resolution cancellation failed: %s",
                    exc,
                )

            try:
                _cancel_idle_release()
            except Exception as exc:
                logger.debug(
                    "Restart idle-release cancellation failed: %s",
                    exc,
                )

            try:
                player = (
                    APP_INSTANCE.player
                    if APP_INSTANCE is not None
                    else None
                )
                if player is not None and hasattr(player, "stop"):
                    player.stop()
            except Exception as exc:
                logger.warning(
                    "Restart player stop failed safely: %s",
                    exc,
                )

            try:
                save_thread = save_queue()
                if save_thread is not None:
                    save_thread.join(timeout=2.0)
                    if save_thread.is_alive():
                        logger.warning(
                            "Queue persistence was still running at restart exit"
                        )
            except Exception as exc:
                logger.warning(
                    "Restart queue persistence failed safely: %s",
                    exc,
                )
        except Exception as exc:
            logger.warning(
                "Controlled restart cleanup failed safely: %s",
                exc,
            )
        finally:
            logger.warning(
                "Exiting the player with code %d for systemd-managed restart",
                _SROVA_RESTART_EXIT_CODE,
            )
            try:
                logging.shutdown()
            finally:
                os._exit(_SROVA_RESTART_EXIT_CODE)

    try:
        timer = threading.Timer(float(delay), _restart)
        timer.daemon = True
        timer.start()
    except Exception:
        with _SROVA_RESTART_LOCK:
            _SROVA_RESTART_SCHEDULED = False
        raise

    return True

# =========================================================================
# Audio output preference / DAC discovery
# =========================================================================

def _audio_output_path():
    os.makedirs(os.path.dirname(_AUDIO_OUTPUT_FILE), exist_ok=True)
    return _AUDIO_OUTPUT_FILE


def _validate_audio_driver(driver):
    driver = str(driver or "").strip()
    if driver not in _VALID_ALSA_DRIVERS:
        raise ValueError("Unsupported ALSA driver")
    return driver


def _validate_audio_device(device):
    device = str(device or "").strip()
    if not re.match(r"^(hw|plughw):\d+,\d+$", device):
        raise ValueError("Unsupported ALSA device. Use hw:X,Y or plughw:X,Y.")
    return device


def _normalise_dac_name(name):
    return re.sub(r"\s+", " ", str(name or "").strip())[:120]


class AudioOutputUnavailable(Exception):
    def __init__(self, detail="", error_code=None):
        self.error_code = error_code or _DAC_NOT_DETECTED_ERROR
        default_detail = (
            _DAC_NOT_DETECTED_MESSAGE
            if self.error_code == _DAC_NOT_DETECTED_ERROR
            else self.error_code
        )
        super().__init__(detail or default_detail)
        self.detail = detail or ""

    def to_payload(self):
        if self.error_code != _DAC_NOT_DETECTED_ERROR:
            return {
                "ok": False,
                "error": self.error_code,
                "message": self.detail or self.error_code,
            }
        return {
            "ok": False,
            "error": _DAC_NOT_DETECTED_ERROR,
            "message": _DAC_NOT_DETECTED_MESSAGE,
        }


def _load_audio_output_config():
    """Load saved audio output preference without touching the active player.

    Returns True when a saved preference was successfully loaded. The return
    value is used during startup so Settings-saved DAC choices survive systemd
    restarts even when older service files still pass --alsa-driver/--alsa-device.
    """
    global ALSA_DRIVER, ALSA_DEVICE, ALSA_DAC_NAME, _AUDIO_OUTPUT_SELECTED
    with _AUDIO_OUTPUT_LOCK:
        _AUDIO_OUTPUT_SELECTED = False
    try:
        path = _audio_output_path()
        if not os.path.exists(path):
            return False
        with open(path, "r") as f:
            data = json.load(f)
        driver = _validate_audio_driver(data.get("alsa_driver", ALSA_DRIVER))
        device = _validate_audio_device(data.get("alsa_device", ALSA_DEVICE))
        name   = _normalise_dac_name(data.get("dac_name", ""))
        with _AUDIO_OUTPUT_LOCK:
            ALSA_DRIVER   = driver
            ALSA_DEVICE   = device
            ALSA_DAC_NAME = name
            _AUDIO_OUTPUT_SELECTED = True
        logger.info("Audio output preference loaded: %s / %s (%s)", driver, device, name or "unnamed")
        return True
    except Exception as e:
        logger.warning("load audio output preference failed: %s", e)
        return False


def _save_audio_output_config(driver, device, dac_name=""):
    path = _audio_output_path()
    data = {
        "alsa_driver": driver,
        "alsa_device": device,
        "dac_name": _normalise_dac_name(dac_name),
    }
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _parse_aplay_devices(output):
    devices = []
    seen = set()
    pattern = re.compile(
        r"card\s+(\d+):\s*([^\[]*)\[([^\]]+)\],\s*device\s+(\d+):\s*([^\[]*)\[([^\]]+)\]",
        re.IGNORECASE,
    )
    for line in str(output or "").splitlines():
        m = pattern.search(line)
        if not m:
            continue
        card_num = m.group(1)
        card_short = _normalise_dac_name(m.group(2))
        card_name = _normalise_dac_name(m.group(3))
        dev_num = m.group(4)
        dev_short = _normalise_dac_name(m.group(5))
        dev_name = _normalise_dac_name(m.group(6))
        device = f"hw:{card_num},{dev_num}"
        if device in seen:
            continue
        seen.add(device)
        name = card_name or dev_name or card_short or dev_short or f"ALSA device {device}"
        devices.append({
            "label": f"{name} — {device}",
            "name": name,
            "driver": "ALSA",
            "device": device,
            "_aplay_card_short": card_short,
            "_aplay_card_name": card_name,
            "_aplay_device_short": dev_short,
            "_aplay_device_name": dev_name,
        })
    return devices


def _alsa_device_numbers(device):
    m = re.match(r"^(?:hw|plughw):(\d+),(\d+)$", str(device or "").strip())
    if not m:
        return None, None
    return m.group(1), m.group(2)


def _install_sigterm_main_loop_handler(loop):
    """Route SIGTERM to the normal GLib main-loop cleanup path."""

    def _request_loop_quit(_signum, _frame):
        loop.quit()

    signal.signal(signal.SIGTERM, _request_loop_quit)
    return _request_loop_quit


def _read_audio_identity_text(path, limit=16384):
    try:
        raw = Path(path).read_bytes()[:limit]
    except Exception:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()


def _read_udev_audio_properties(card_num, udev_root=None):
    root = Path(udev_root or _AUDIO_UDEV_DATA_ROOT)
    properties = {}
    content = _read_audio_identity_text(root / f"+sound:card{card_num}")
    for raw_line in content.splitlines():
        if not raw_line.startswith("E:") or "=" not in raw_line:
            continue
        key, value = raw_line[2:].split("=", 1)
        properties[key.strip()] = value.strip()
    return properties


def _usb_removable_value(device_path):
    try:
        candidates = [Path(device_path)] + list(Path(device_path).parents)
    except Exception:
        return ""
    for candidate in candidates:
        value = _read_audio_identity_text(candidate / "removable", limit=64).lower()
        if value in ("fixed", "removable", "unknown"):
            return value
    return ""


def _audio_device_metadata(
    device_info,
    sys_root=None,
    proc_root=None,
    udev_root=None,
):
    card_num, device_num = _alsa_device_numbers(device_info.get("device"))
    metadata = {
        "card_num": card_num or "",
        "device_num": device_num or "",
        "card_id": "",
        "pcm_info": "",
        "sysfs_path": "",
        "driver_path": "",
        "usb_removable": "",
        "device_tree_compatible": "",
        "udev": {},
        "aplay_identity": " ".join(
            str(device_info.get(key) or "")
            for key in (
                "name",
                "_aplay_card_short",
                "_aplay_card_name",
                "_aplay_device_short",
                "_aplay_device_name",
            )
        ),
    }
    if card_num is None or device_num is None:
        return metadata

    sys_base = Path(sys_root or _AUDIO_SYS_ROOT)
    proc_base = Path(proc_root or _AUDIO_PROC_ROOT)
    card_link = sys_base / "class" / "sound" / f"card{card_num}"
    device_link = card_link / "device"
    try:
        metadata["sysfs_path"] = os.path.realpath(str(device_link))
    except Exception:
        metadata["sysfs_path"] = ""
    try:
        metadata["driver_path"] = os.path.realpath(str(device_link / "driver"))
    except Exception:
        metadata["driver_path"] = ""

    metadata["card_id"] = _read_audio_identity_text(proc_base / f"card{card_num}" / "id")
    metadata["pcm_info"] = _read_audio_identity_text(
        proc_base / f"card{card_num}" / f"pcm{device_num}p" / "info"
    )
    metadata["udev"] = _read_udev_audio_properties(card_num, udev_root=udev_root)
    metadata["usb_removable"] = _usb_removable_value(metadata["sysfs_path"])

    compatible_parts = []
    try:
        current = Path(metadata["sysfs_path"])
        for candidate in [current] + list(current.parents)[:8]:
            compatible = _read_audio_identity_text(candidate / "of_node" / "compatible")
            if compatible and compatible not in compatible_parts:
                compatible_parts.append(compatible)
    except Exception:
        pass
    metadata["device_tree_compatible"] = " ".join(compatible_parts)
    return metadata


def _audio_device_recommendation_from_metadata(metadata):
    properties = dict(metadata.get("udev") or {})
    form_factor = str(properties.get("SOUND_FORM_FACTOR") or "").strip().lower()
    bus = str(properties.get("ID_BUS") or "").strip().lower()
    usb_driver = str(properties.get("ID_USB_DRIVER") or "").strip().lower()
    driver_path = str(metadata.get("driver_path") or "").lower()
    sysfs_path = str(metadata.get("sysfs_path") or "").lower()
    removable = str(metadata.get("usb_removable") or "").strip().lower()

    usb_topology = (
        bus == "usb"
        or usb_driver == "snd-usb-audio"
        or driver_path.endswith("/snd-usb-audio")
        or bool(re.search(r"/usb\d+(?:/|$)", sysfs_path))
    )
    if usb_topology and form_factor not in ("internal", "webcam") and removable != "fixed":
        return {
            "recommended": True,
            "recommendation": "external_usb",
            "recommendation_reason": "External USB audio device",
        }

    identity_text = " ".join(
        [
            str(metadata.get("card_id") or ""),
            str(metadata.get("pcm_info") or ""),
            str(metadata.get("aplay_identity") or ""),
            str(metadata.get("device_tree_compatible") or ""),
            sysfs_path,
            driver_path,
        ]
    ).lower()
    identity_compact = re.sub(r"[^a-z0-9]+", "", identity_text)
    for token in _RECOMMENDED_AUDIO_HAT_TOKENS:
        token_compact = re.sub(r"[^a-z0-9]+", "", token.lower())
        if token_compact and token_compact in identity_compact:
            return {
                "recommended": True,
                "recommendation": "supported_audio_hat",
                "recommendation_reason": "Supported audio HAT",
            }

    return {
        "recommended": False,
        "recommendation": "other",
        "recommendation_reason": "Other or unverified system output",
    }


def _audio_device_recommendation(device_info):
    metadata = _audio_device_metadata(device_info)
    return _audio_device_recommendation_from_metadata(metadata)


def _dac_identity_token_text(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _dac_identity_matches(saved_name, *parts):
    saved = _normalise_dac_name(saved_name)
    if not saved:
        return True
    haystack = " ".join(_normalise_dac_name(p) for p in parts if p)
    saved_compact = _dac_identity_token_text(saved)
    haystack_compact = _dac_identity_token_text(haystack)
    if saved_compact and saved_compact in haystack_compact:
        return True
    tokens = [t for t in re.split(r"[^a-z0-9]+", saved.lower()) if len(t) >= 2]
    return bool(tokens) and all(t in haystack.lower() for t in tokens)


def _selected_audio_output_available_for_playback():
    """Strict playback-only DAC presence check.

    Unlike _discover_audio_devices(), this never re-inserts the saved output.
    It matches the selected hw/plughw card and device against raw aplay -l
    output and, when saved, requires the DAC identity to still match.
    """
    with _AUDIO_OUTPUT_LOCK:
        output_selected = _AUDIO_OUTPUT_SELECTED
        driver = ALSA_DRIVER
        device = ALSA_DEVICE
        dac_name = ALSA_DAC_NAME

    if not output_selected:
        return False, "no audio output selected"

    if driver not in _VALID_ALSA_DRIVERS:
        return False, f"unsupported ALSA driver: {driver}"
    card_num, dev_num = _alsa_device_numbers(device)
    if card_num is None or dev_num is None:
        return False, f"unsupported ALSA device: {device}"

    try:
        res = subprocess.run(
            ["aplay", "-l"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
    except Exception as e:
        return False, f"aplay failed: {e}"

    pattern = re.compile(
        r"card\s+(\d+):\s*([^\[]*)\[([^\]]+)\],\s*device\s+(\d+):\s*([^\[]*)\[([^\]]+)\]",
        re.IGNORECASE,
    )
    exact_line = ""
    for line in str(output or "").splitlines():
        m = pattern.search(line)
        if not m:
            continue
        if m.group(1) != card_num or m.group(4) != dev_num:
            continue
        exact_line = line.strip()
        if _dac_identity_matches(dac_name, line, m.group(2), m.group(3), m.group(5), m.group(6)):
            return True, ""
        return False, f"selected ALSA device {device} is now {exact_line}"

    return False, f"selected ALSA device {device} not found"


def _native_audio_allowed(operation="playback_start", *, player=None, **_details):
    """A stale adapter cannot claim or start the current player's output."""
    if APP_INSTANCE is None:
        return player is None
    owner = getattr(APP_INSTANCE, "player", None)
    return owner is not None and (player is None or player is owner)


def _install_native_audio_guard(player):
    setter = getattr(player, "set_native_audio_guard", None)
    if not callable(setter):
        return False

    def allowed(operation="playback_start", **details):
        return _native_audio_allowed(operation, player=player, **details)

    setter(allowed)
    return True


def _require_audio_output_for_playback(reason="playback"):
    if not _native_audio_allowed("playback_start", source="intentional-play"):
        logger.warning("Native playback blocked before %s", reason)
        raise AudioOutputUnavailable(
            _NATIVE_PLAYBACK_BLOCKED,
            error_code=_NATIVE_PLAYBACK_BLOCKED,
        )
    ok, detail = _selected_audio_output_available_for_playback()
    if ok:
        return True
    logger.warning("DAC unavailable before %s: %s", reason, detail)
    raise AudioOutputUnavailable(detail)


def _read_alsa_devices(*, strict=False):
    result = subprocess.run(
        ["aplay", "-l"],
        check=False,
        capture_output=True,
        text=True,
        timeout=3,
    )
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    if strict and result.returncode != 0 and "no soundcards found" not in output.lower():
        raise OSError(f"aplay device discovery failed ({result.returncode})")
    return _parse_aplay_devices(output)


def _discover_audio_devices(include_other=None):
    try:
        devices = _read_alsa_devices()
    except Exception as e:
        logger.debug("aplay device discovery failed: %s", e)
        devices = []

    if include_other is None:
        include_other = not _recommended_audio_outputs_only()

    visible = []
    for raw_device in devices:
        recommendation = _audio_device_recommendation(raw_device)
        device = {
            "label": raw_device.get("label"),
            "name": raw_device.get("name"),
            "driver": raw_device.get("driver"),
            "device": raw_device.get("device"),
            "recommended": bool(recommendation.get("recommended")),
            "recommendation": recommendation.get("recommendation") or "other",
            "recommendation_reason": recommendation.get("recommendation_reason") or "",
        }
        if device["recommended"] or include_other:
            visible.append(device)

    visible.sort(key=lambda item: (
        0 if item.get("recommended") else 1,
        str(item.get("name") or "").lower(),
        str(item.get("device") or ""),
    ))
    return visible


def _find_discovered_audio_device(device):
    target = str(device or "").strip()
    for candidate in _discover_audio_devices(include_other=True):
        if str(candidate.get("device") or "").strip() == target:
            return candidate
    return None


# P13_SAVED_DAC_NUMERIC_BINDING_RECOVERY
def _discovered_audio_device_matches_saved_identity(candidate, saved_name):
    """Return True only when a discovered device matches saved DAC identity."""
    if not candidate:
        return False
    saved = _normalise_dac_name(saved_name)
    if not saved:
        return True
    return _dac_identity_matches(
        saved,
        candidate.get("name"),
        candidate.get("label"),
    )


def _reresolve_saved_audio_output_binding(*, _return_status=False):
    """Relocate an existing saved hw:X,Y binding by its saved DAC identity.

    This never establishes first-run selection authority. It operates only
    when a valid saved output is already authoritative, preserves the saved
    PCM device number, requires one unique identity match, and routes the
    physical-binding change through the normal preference setter.

    Private status mode lets the automatic recovery watch distinguish an
    already-correct binding from a DAC that has not enumerated yet.
    """

    def _result(status):
        if _return_status:
            return status
        return status == "relocated"

    with _AUDIO_OUTPUT_LOCK:
        output_selected = _AUDIO_OUTPUT_SELECTED
        driver = str(ALSA_DRIVER or "").strip()
        saved_device = str(ALSA_DEVICE or "").strip()
        saved_name = _normalise_dac_name(ALSA_DAC_NAME)

    # P6: enumeration never creates selection authority.
    if not output_selected:
        return _result("ineligible")

    # Without persisted DAC identity there is no safe automatic relocation key.
    if not saved_name:
        return _result("ineligible")

    if driver not in _VALID_ALSA_DRIVERS:
        return _result("ineligible")

    # Current Settings persistence uses direct hw:X,Y. Legacy plughw entries
    # remain fail-closed rather than being silently rewritten.
    if not saved_device.startswith("hw:"):
        return _result("ineligible")

    _saved_card, saved_device_number = _alsa_device_numbers(saved_device)
    if saved_device_number is None:
        return _result("ineligible")

    devices = _discover_audio_devices(include_other=True)

    current = next(
        (
            candidate
            for candidate in devices
            if str(candidate.get("device") or "").strip() == saved_device
        ),
        None,
    )

    if _discovered_audio_device_matches_saved_identity(
        current,
        saved_name,
    ):
        return _result("resolved")

    matches = []

    for candidate in devices:
        candidate_device = str(candidate.get("device") or "").strip()

        _candidate_card, candidate_device_number = _alsa_device_numbers(
            candidate_device
        )

        if candidate_device_number != saved_device_number:
            continue

        if _discovered_audio_device_matches_saved_identity(
            candidate,
            saved_name,
        ):
            matches.append(candidate)

    if len(matches) == 0:
        return _result("pending")

    if len(matches) > 1:
        logger.warning(
            "Saved DAC identity relocation is ambiguous: "
            "device=%s name=%s matches=%d",
            saved_device,
            saved_name,
            len(matches),
        )
        return _result("ambiguous")

    target = matches[0]
    target_device = str(target.get("device") or "").strip()

    if not target_device or target_device == saved_device:
        return _result("pending")

    try:
        _set_audio_output_preference(
            driver,
            target_device,
            target.get("name") or saved_name,
            _allow_saved_rebind=True,
        )
    except Exception as exc:
        logger.warning(
            "Saved DAC identity relocation failed safely: "
            "%s -> %s (%s)",
            saved_device,
            target_device,
            type(exc).__name__,
        )
        return _result("blocked")

    logger.info(
        "Saved DAC numeric binding relocated: %s -> %s (%s)",
        saved_device,
        target_device,
        saved_name,
    )

    return _result("relocated")


def _saved_audio_output_reresolve_tick(attempt=1):
    """Retry unresolved saved-DAC identity without fixed boot sleeps."""
    global _AUDIO_OUTPUT_RERESOLVE_SOURCE

    _AUDIO_OUTPUT_RERESOLVE_SOURCE = 0

    status = _reresolve_saved_audio_output_binding(
        _return_status=True,
    )

    if status in ("ineligible", "resolved", "relocated"):
        logger.info(
            "Saved DAC recovery watch complete: status=%s attempt=%d",
            status,
            int(attempt),
        )
        return False

    delay_ms = (
        _AUDIO_OUTPUT_RERESOLVE_FAST_MS
        if int(attempt) < _AUDIO_OUTPUT_RERESOLVE_FAST_ATTEMPTS
        else _AUDIO_OUTPUT_RERESOLVE_SLOW_MS
    )

    logger.info(
        "Saved DAC recovery deferred: status=%s attempt=%d retry_ms=%d",
        status,
        int(attempt),
        int(delay_ms),
    )

    _AUDIO_OUTPUT_RERESOLVE_SOURCE = GLib.timeout_add(
        delay_ms,
        lambda: _saved_audio_output_reresolve_tick(attempt + 1),
    )

    return False


def _register_saved_audio_output_reresolve():
    """Resolve a saved DAC immediately, then watch only while unresolved."""
    global _AUDIO_OUTPUT_RERESOLVE_SOURCE

    with _AUDIO_OUTPUT_LOCK:
        output_selected = _AUDIO_OUTPUT_SELECTED

    # P6: no saved selection means no probing and no watch.
    if not output_selected:
        return 0

    if _AUDIO_OUTPUT_RERESOLVE_SOURCE:
        return _AUDIO_OUTPUT_RERESOLVE_SOURCE

    status = _reresolve_saved_audio_output_binding(
        _return_status=True,
    )

    if status in ("ineligible", "resolved", "relocated"):
        return 0

    _AUDIO_OUTPUT_RERESOLVE_SOURCE = GLib.timeout_add(
        _AUDIO_OUTPUT_RERESOLVE_FAST_MS,
        lambda: _saved_audio_output_reresolve_tick(1),
    )

    return _AUDIO_OUTPUT_RERESOLVE_SOURCE


def _resolve_dac_name(device=None):
    target = str(device or ALSA_DEVICE or "").strip()
    with _AUDIO_OUTPUT_LOCK:
        saved_name = ALSA_DAC_NAME
    for d in _discover_audio_devices(include_other=True):
        if d.get("device") == target:
            return _normalise_dac_name(d.get("name"))
    return saved_name or target


def _audio_output_locked_state():
    player = APP_INSTANCE.player if APP_INSTANCE is not None else None
    playing = False
    exclusive = False
    if player is not None:
        try:
            playing = bool(player.is_playing())
        except Exception:
            playing = False
        try:
            exclusive = bool(getattr(player, "exclusive_lock_mode", False))
        except Exception:
            exclusive = False
    return {
        "playing": playing,
        "exclusive": exclusive,
        "dac_locked": bool(playing or exclusive),
    }


def _audio_output_state():
    with _AUDIO_OUTPUT_LOCK:
        output_selected = _AUDIO_OUTPUT_SELECTED
        driver = ALSA_DRIVER
        device = ALSA_DEVICE
        # Keep /status lightweight: do not run aplay during polling.
        # The Settings devices endpoint resolves friendly names on demand.
        name = (ALSA_DAC_NAME or ALSA_DEVICE) if output_selected else ""
    out = {
        "output_selected": output_selected,
        "alsa_driver": driver,
        "alsa_device": device,
        "dac_name": name,
    }
    out.update(_audio_output_locked_state())
    return out


def _audio_output_settings_state():
    out = _audio_output_state()
    with _AUDIO_OUTPUT_LOCK:
        saved_name = ALSA_DAC_NAME
    selected = (
        _find_discovered_audio_device(out.get("alsa_device"))
        if out.get("output_selected") is True
        else None
    )
    if (
        selected is not None
        and not _discovered_audio_device_matches_saved_identity(
            selected,
            saved_name,
        )
    ):
        selected = None
    recommended_only = _recommended_audio_outputs_only()
    out.update({
        "recommended_only": recommended_only,
        "device_available": bool(selected),
        "device_recommended": bool(selected and selected.get("recommended")),
        "device_recommendation": (
            selected.get("recommendation") if selected else "unavailable"
        ),
        "device_recommendation_reason": (
            selected.get("recommendation_reason")
            if selected else
            "The saved output is not currently available."
        ),
        "device_selectable": bool(
            selected and (selected.get("recommended") or not recommended_only)
        ),
        "other_audio_output_warning_version": _OTHER_AUDIO_OUTPUT_WARNING_VERSION,
    })
    return out


_DAC_WATCH_IDENTITY_FIELDS = ("dac_name", "alsa_driver", "alsa_device")


def _dac_watch_identity(data):
    return tuple(data.get(name) for name in _DAC_WATCH_IDENTITY_FIELDS)


def _probe_active_dac_availability():
    player = getattr(APP_INSTANCE, "player", None)
    audio = _tidal_ram.active_audio
    generation = _tidal_ram.active_prepared_generation
    if (player is None or audio is None or generation is None or _tidal_ram.preparation
            or generation != getattr(player, "prepared_generation", None) or not player.is_playing()):
        return None
    route = player.get_prepared_output_status() or {}
    if route.get("actual") != "source-pages" or route.get("generation") != generation:
        return None
    with _AUDIO_OUTPUT_LOCK:
        if not _AUDIO_OUTPUT_SELECTED:
            return None
        saved_name, driver, device = ALSA_DAC_NAME, ALSA_DRIVER, ALSA_DEVICE
        expected = (saved_name or device, driver, device)

    devices = _read_alsa_devices(strict=True)
    candidate = next((item for item in devices if item["device"] == device), None)
    with _AUDIO_OUTPUT_LOCK:
        current = (ALSA_DAC_NAME or ALSA_DEVICE, ALSA_DRIVER, ALSA_DEVICE)
        selected = _AUDIO_OUTPUT_SELECTED
    if (not selected or expected != current
            or getattr(APP_INSTANCE, "player", None) is not player or _tidal_ram.preparation
            or _tidal_ram.active_audio is not audio or _tidal_ram.active_prepared_generation != generation
            or player.prepared_generation != generation or not player.is_playing()):
        return None
    return {
        "dac_name": expected[0], "alsa_driver": driver, "alsa_device": device,
        "output_selected": True, "device_available": _discovered_audio_device_matches_saved_identity(candidate, saved_name),
    }


def _publish_dac_availability(proof):
    global _DAC_PUBLISHED_PROOF
    with _DAC_PROOF_LOCK:
        cursor = _publish_tidal_playback_change("dac-availability", dac_availability=proof)
        _DAC_PUBLISHED_PROOF = cursor, proof


_dac_availability_watch = DacAvailabilityWatch(_probe_active_dac_availability, _publish_dac_availability)


def _dac_proof_at_cursor(cursor, identity):
    with _DAC_PROOF_LOCK:
        committed = _DAC_PUBLISHED_PROOF
        proof = _dac_availability_watch.sample()
        if (not proof or not committed or proof != committed[1] or _dac_watch_identity(proof) != identity
                or committed[0].epoch != cursor.epoch or committed[0].seq > cursor.seq):
            return None
        return proof


def _status_dac_availability(status, cursor):
    if (status.get("playing") is not True or status.get("source") != "tidal"
            or status.get("current_track_valid") is not True or status.get("playback_state") != "playing"
            or status.get("tidal_memory_pending") or status.get("prepared_output_error")
            or (status.get("prepared_output") or {}).get("actual") != "source-pages"):
        return None
    return _dac_proof_at_cursor(cursor, _dac_watch_identity(status))


def _dac_output_topology_signature():
    if _DAC_OUTPUT_OBSERVER is None:
        return None
    monitor, root_identity = _DAC_OUTPUT_OBSERVER
    if monitor.is_cancelled():
        return None
    with _AUDIO_OUTPUT_LOCK:
        selected, name, driver, device = _AUDIO_OUTPUT_SELECTED, ALSA_DAC_NAME, ALSA_DRIVER, ALSA_DEVICE
    card, pcm = _alsa_device_numbers(device)
    if not selected or card is None or pcm is None:
        return None

    def node_signature(path):
        try:
            node = path.stat()
        except FileNotFoundError:
            return None
        return (node.st_dev, node.st_ino, node.st_rdev, node.st_mode, node.st_ctime_ns)

    try:
        root = _DAC_SOUND_ROOT.stat()
        if (root.st_dev, root.st_ino) != root_identity:
            return None
        control_node = node_signature(_DAC_SOUND_ROOT / f"controlC{card}")
        playback_node = node_signature(_DAC_SOUND_ROOT / f"pcmC{card}D{pcm}p")
        other_pcm_nodes = () if playback_node else tuple(
            (path.name, node_signature(path)) for path in sorted(_DAC_SOUND_ROOT.glob(f"pcmC*D{pcm}p"))
        )
        card_id = _read_audio_identity_text(_AUDIO_PROC_ROOT / f"card{card}" / "id")
        pcm_info = _read_audio_identity_text(_AUDIO_PROC_ROOT / f"card{card}" / f"pcm{pcm}p" / "info")
    except OSError:
        return None
    if control_node and playback_node and not (card_id and pcm_info):
        return None
    return (name, driver, device, control_node, playback_node, card_id, pcm_info, other_pcm_nodes)


def _refresh_dac_observer(*, changed=False, repair=False):
    if repair:
        _tidal_memory_monitor_output()
    with _DAC_OBSERVER_LOCK:
        _dac_availability_watch.observe_topology(_dac_output_topology_signature(), changed=changed)


def _cached_dac_availability(cursor):
    output = _audio_output_state()
    if not output["playing"] or not output["output_selected"]:
        return None
    return _dac_proof_at_cursor(cursor, _dac_watch_identity(output))


def _quality_tier_from_stream(sample_rate=None, bit_depth=None):
    """Return the same quality tier used by the UI colour logic.

    This helper is intentionally read-only. It does not touch the player,
    DAC lock/release flow, or ALSA configuration.
    """
    try:
        sr = int(sample_rate or 0)
    except Exception:
        sr = 0
    try:
        bd = int(bit_depth or 0)
    except Exception:
        bd = 0
    if bd >= 24 or sr > 48000:
        return "hires"
    if sr or bd:
        return "cd"
    return "unknown"


def _quality_label_from_stream(codec=None, sample_rate=None, bit_depth=None):
    parts = []
    if codec:
        parts.append(str(codec).upper())
    try:
        bd = int(bit_depth or 0)
    except Exception:
        bd = 0
    try:
        sr = int(sample_rate or 0)
    except Exception:
        sr = 0
    if bd:
        parts.append(f"{bd}BIT")
    if sr:
        khz = (sr / 1000.0)
        label = (f"{khz:.1f}" if khz % 1 else f"{int(khz)}")
        parts.append(f"{label}KHZ")
    return " / ".join(parts)


def _bounded_int(value, default, minimum=1, maximum=300):
    try:
        out = int(float(value or default))
    except Exception:
        out = int(default)
    return max(int(minimum), min(int(out), int(maximum)))


def _queue_current_snapshot():
    with _QUEUE_LOCK:
        if PLAY_QUEUE and 0 <= QUEUE_INDEX < len(PLAY_QUEUE):
            track_id = str(PLAY_QUEUE[QUEUE_INDEX])
            return track_id, dict(PLAY_QUEUE_META_CACHE.get(track_id, {}) or {})
    return None, {}


def _status_playback_context(player):
    """Only expose resumable TIDAL tracks, even with a queue from an older release."""
    try:
        is_playing = bool(player.is_playing()) if player is not None else False
    except Exception:
        is_playing = False

    queue_track_id, queue_meta = _queue_current_snapshot()

    context = CURRENT_CONTEXT
    context_track_id = str(context.get("track_id") or "")
    if ((queue_track_id and _queue_item_source(queue_track_id, queue_meta) != "tidal")
            or (context_track_id and _queue_item_source(context_track_id, context) != "tidal")):
        return {
            "playback_state": "idle",
            "current_track_valid": False,
            "source": None,
            "current_track_id": None,
            "context": {},
        }

    if queue_track_id and context_track_id and context_track_id != str(queue_track_id):
        if is_playing and queue_meta:
            derived = {
                "track_id": queue_track_id,
                "title": queue_meta.get("title") or "",
                "artist": queue_meta.get("artist") or "",
                "artist_id": queue_meta.get("artist_id") or "",
                "cover": queue_meta.get("cover") or "",
                "duration": queue_meta.get("duration") or 0,
                "album": queue_meta.get("album") or "",
                "album_id": queue_meta.get("album_id") or "",
                "context_title": queue_meta.get("context_title") or "",
                "context_type": queue_meta.get("context_type") or "",
                "context_id": queue_meta.get("context_id") or "",
            }
            return {
                "playback_state": "playing",
                "current_track_valid": True,
                "source": _queue_item_source(queue_track_id, queue_meta),
                "current_track_id": queue_track_id,
                "context": derived,
            }
        return {
            "playback_state": "idle",
            "current_track_valid": False,
            "source": None,
            "current_track_id": None,
            "context": {},
        }

    if context_track_id:
        if not queue_track_id and not is_playing:
            return {
                "playback_state": "idle",
                "current_track_valid": False,
                "source": None,
                "current_track_id": None,
                "context": {},
            }
        return {
            "playback_state": "playing" if is_playing else "paused",
            "current_track_valid": True,
            "source": "tidal",
            "current_track_id": context_track_id,
            "context": context,
        }

    return {
        "playback_state": "idle",
        "current_track_valid": False,
        "source": None,
        "current_track_id": None,
        "context": {},
    }


def _tidal_account_display_name():
    """Return a safe logged-in Tidal account label, without exposing secrets."""
    try:
        backend = APP_INSTANCE.backend if APP_INSTANCE else None
        if not backend or not backend.check_login():
            return ""
        user = getattr(getattr(backend, "session", None), "user", None)
        if not user:
            return ""
        for attr in ("username", "email"):
            value = getattr(user, attr, "")
            if callable(value):
                value = value()
            value = str(value or "").strip()
            if value:
                return value
        first = str(getattr(user, "first_name", "") or "").strip()
        last = str(getattr(user, "last_name", "") or "").strip()
        full_name = " ".join([part for part in (first, last) if part]).strip()
        if full_name:
            return full_name
        profile = getattr(user, "profile_metadata", None)
        if isinstance(profile, dict):
            for key in ("username", "email", "name"):
                value = str(profile.get(key) or "").strip()
                if value:
                    return value
    except Exception as e:
        logger.debug("Could not read Tidal account display name: %s", e)
    return ""


def _reset_idle_playback_context():
    """Clear now-playing/session metadata after an intentional full stop."""
    global PLAYBACK_START_TIME
    for key in list(CURRENT_STREAM_INFO.keys()):
        CURRENT_STREAM_INFO[key] = None
    for key in (
        "channels",
        "observed_sample_rate",
        "observed_bit_depth",
        "output_sample_rate",
        "output_bit_depth",
        "output_channels",
    ):
        CURRENT_STREAM_INFO.pop(key, None)
    CURRENT_CONTEXT.update({
        "track_id": None,
        "title": None,
        "artist": None,
        "artist_id": None,
        "cover": None,
        "duration": 0,
        "album": None,
        "album_id": None,
        "context_title": None,
        "context_type": None,
        "context_id": None,
    })
    PLAYBACK_START_TIME = None


def _finalize_end_of_queue_playback(reason):
    """Stop final queue playback while preserving queue/repeat/shuffle state."""
    _invalidate_tidal_stream_resolution(reason)
    global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID
    logger.info("%s", reason)
    try:
        player = APP_INSTANCE.player if APP_INSTANCE is not None else None
        if player is not None and hasattr(player, "stop"):
            player.stop()
            if _tidal_ram.ram_daily and not player.is_playing() and not getattr(player, "output_error", None):
                record_phase("output_ended", CURRENT_CONTEXT.get("track_id") or "-")
                _tidal_ram.cancel_lookahead()
                threading.Thread(target=_tidal_memory_publish_idle_cache, args=(player,),
                                 name="srova-cache-idle", daemon=True).start()
    except Exception as e:
        logger.debug("End-of-queue player.stop() failed: %s", e)
    PAUSED_PLAYBACK_POSITION = 0.0
    PAUSED_PLAYBACK_TRACK_ID = None
    _disarm_queue_auto_advance(reason)
    _reset_idle_playback_context()
    _schedule_idle_release(5)
    _publish_tidal_playback_change("end")
    return False


def _tidal_memory_publish_idle_cache(player):
    with _tidal_ram.navigation_lock:
        if (_tidal_ram.preparation is not None or _tidal_ram.starting or player.is_playing()
                or getattr(player, "prepared_generation", None) is not None):
            return
        try:
            _tidal_ram.flush_quiet_cache()
        except OSError as error:
            logger.warning("Could not publish idle TIDAL cache: %s", error)


def _bit_perfect_state(audio_state=None):
    """Build a pragmatic, backend-confirmed Bit Perfect readout.

    Important: this function is observational only. It must never configure,
    claim, release, pause, resume, or otherwise affect the active pipeline.
    """
    audio_state = dict(audio_state or _audio_output_state())
    driver = str(audio_state.get("alsa_driver") or "").strip()
    device = str(audio_state.get("alsa_device") or "").strip()
    codec = CURRENT_STREAM_INFO.get("codec")
    sample_rate = CURRENT_STREAM_INFO.get("sample_rate")
    bit_depth = CURRENT_STREAM_INFO.get("bit_depth")
    tier = _quality_tier_from_stream(sample_rate, bit_depth)
    label = _quality_label_from_stream(codec, sample_rate, bit_depth)

    player = APP_INSTANCE.player if APP_INSTANCE is not None else None
    try:
        playing = bool(player.is_playing()) if player is not None else False
    except Exception:
        playing = False
    try:
        exclusive = bool(getattr(player, "exclusive_lock_mode", False)) if player is not None else False
    except Exception:
        exclusive = False

    payload = {
        "quality_tier": tier,
        "quality_label": label,
        "source_format": codec,
        "source_sample_rate": sample_rate,
        "source_bit_depth": bit_depth,
        "source_channels": None,
        "output_sample_rate": None,
        "output_bit_depth": None,
        "output_rate_confidence": "unknown",
        "software_volume": 1.0,
        "dsp_active": False,
        "resampling_active": False,
        "bit_perfect_path_confirmed": False,
        "bit_perfect_confidence": "unconfirmed",
        "bit_perfect_reason": "Bit Perfect Unconfirmed",
    }

    if not audio_state.get("dac_locked"):
        payload["bit_perfect_reason"] = "DAC not locked"
        return payload
    if not exclusive:
        payload["bit_perfect_reason"] = "Exclusive output not active"
        return payload
    if not playing:
        payload["bit_perfect_reason"] = "Nothing playing"
        return payload
    if driver not in _VALID_ALSA_DRIVERS:
        payload["bit_perfect_reason"] = "Output driver is not direct ALSA"
        return payload
    if not re.match(r"^hw:\d+,\d+$", device):
        payload["bit_perfect_reason"] = "Output device is not a direct hw ALSA path"
        return payload
    if not sample_rate:
        payload["bit_perfect_reason"] = "Source sample rate unknown"
        return payload
    if not bit_depth:
        payload["bit_perfect_reason"] = "Source bit depth unknown"
        return payload
    payload.update({
        "output_sample_rate": sample_rate,
        "output_bit_depth": bit_depth,
        "output_rate_confidence": "srova_native_direct_alsa",
        "bit_perfect_path_confirmed": True,
        "bit_perfect_confidence": "srova_confirmed_pragmatic",
        "bit_perfect_reason": (
            "Confirmed direct %s output, direct hw device, native stream rate, "
            "no DSP/resampling, unity software volume"
            % ("ALSA mmap" if driver == "alsa_mmap" else "ALSA")
        ),
    })
    return payload


def _set_audio_output_preference(
    driver,
    device,
    dac_name="",
    *,
    _allow_saved_rebind=False,
):
    global ALSA_DRIVER, ALSA_DEVICE, ALSA_DAC_NAME, _AUDIO_OUTPUT_SELECTED
    driver = _validate_audio_driver(driver)
    device = _validate_audio_device(device)
    discovered = _find_discovered_audio_device(device)
    if not discovered:
        raise ValueError("Selected ALSA output is not currently available.")
    if (
        not _allow_saved_rebind
        and _recommended_audio_outputs_only()
        and not discovered.get("recommended")
    ):
        raise ValueError(
            "This is an Other output. Turn off Only show recommended devices "
            "and accept the Volume Safety warning before selecting it."
        )
    name = _normalise_dac_name(discovered.get("name")) or device
    # Serialize settings writes without holding the playback state lock across disk I/O.
    with _AUDIO_PREFERENCE_WRITE_LOCK:
        _save_audio_output_config(driver, device, name)
        with _AUDIO_OUTPUT_LOCK:
            previous = (ALSA_DAC_NAME, ALSA_DRIVER, ALSA_DEVICE, _AUDIO_OUTPUT_SELECTED)
            ALSA_DRIVER = driver
            ALSA_DEVICE = device
            ALSA_DAC_NAME = name
            _AUDIO_OUTPUT_SELECTED = True
    if previous != (name, driver, device, True):
        _refresh_dac_observer(changed=True, repair=True)
        _publish_tidal_playback_change("output-identity")
    logger.info("Audio output preference saved: %s / %s (%s)", driver, device, name or "unnamed")
    return _audio_output_settings_state()


# =========================================================================
# App settings persistence
# =========================================================================

def _load_app_settings():
    with _APP_SETTINGS_LOCK:
        try:
            if os.path.exists(_APP_SETTINGS_FILE):
                with open(_APP_SETTINGS_FILE, "r") as f:
                    data = json.load(f) or {}
                if isinstance(data, dict):
                    _APP_SETTINGS.update({
                        key: value for key, value in data.items()
                        if key not in _RETIRED_SETTING_KEYS
                    })
        except Exception as e:
            logger.warning("load_app_settings failed: %s", e)


def _save_app_settings():
    with _APP_SETTINGS_LOCK:
        return _write_app_settings(_APP_SETTINGS)


def _write_app_settings(data):
    try:
        os.makedirs(os.path.dirname(_APP_SETTINGS_FILE), exist_ok=True)
        tmp = _APP_SETTINGS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _APP_SETTINGS_FILE)
        return True
    except Exception as e:
        logger.warning("save_app_settings failed: %s", e)
        return False


def _load_tidal_warp_setting():
    with _APP_SETTINGS_LOCK:
        enabled = _APP_SETTINGS.get("tidal_warp_enabled")
        tidal_memory.media_proxy_enabled = enabled if type(enabled) is bool else None


def _tidal_warp_state():
    route = getattr(tidal_memory, "media_proxy_route", None)
    choice = getattr(tidal_memory, "media_proxy_enabled", None)
    return {
        "ok": True,
        "available": route is not None,
        "enabled": route is not None if choice is None else choice,
        "route": route() if route is not None else "direct",
    }


def _set_tidal_warp(payload):
    if (not isinstance(payload, dict) or set(payload) != {"enabled"}
            or type(payload["enabled"]) is not bool):
        return 400, {"ok": False, "error": "invalid_request"}
    with _APP_SETTINGS_LOCK:
        enabled = payload["enabled"]
        if enabled and not _tidal_warp_state()["available"]:
            return 409, {"ok": False, "error": "warp_unavailable"}
        new_settings = {**_APP_SETTINGS, "tidal_warp_enabled": enabled}
        if not _write_app_settings(new_settings):
            return 500, {"ok": False, "error": "save_failed"}
        _APP_SETTINGS.update(new_settings)
        tidal_memory.media_proxy_enabled = enabled
        return 200, _tidal_warp_state()


def _playback_output_preferences():
    # Keep the old file intact for rollback. Only the driver chooses geometry.
    return {"mode": "source-pages", "buffer_ms": 4, "period_ms": 2}


def _prepared_output_geometry(player, generation=None):
    get_geometry = getattr(player, "get_prepared_output_geometry", None)
    geometry = get_geometry() if callable(get_geometry) else None
    if (isinstance(geometry, dict) and geometry.get("mode") == "source-pages"
            and (generation is None or geometry.get("generation") == generation)):
        rate, buffer_frames, period_frames = (geometry.get(key) for key in
                                              ("sample_rate", "buffer_frames", "period_frames"))
        if all(type(value) is int and value > 0 for value in (rate, buffer_frames, period_frames)):
            return {
                "mode": geometry["mode"], "sample_rate": rate,
                "buffer_frames": buffer_frames, "period_frames": period_frames,
                "buffer_ms": buffer_frames * 1000 / rate, "period_ms": period_frames * 1000 / rate,
            }
    return None


def _load_tidal_storage_settings():
    with _APP_SETTINGS_LOCK:
        ram_limit = _APP_SETTINGS.get("tidal_ram_limit_bytes")
        disk_limit = _APP_SETTINGS.get("tidal_disk_limit_bytes")
        pcm_limit = _APP_SETTINGS.get("tidal_pcm_limit_bytes")
    if type(disk_limit) is int and 0 <= disk_limit <= sys.maxsize:
        _tidal_ram.disk.limit = disk_limit
    if type(ram_limit) is int and 0 < ram_limit <= sys.maxsize:
        _tidal_ram.set_ram_limit(ram_limit)
    if type(pcm_limit) is int and pcm_limit in tidal_memory.PCM_LIMITS:
        _tidal_ram.set_pcm_limit(pcm_limit)


def _persist_tidal_storage_settings(ram_limit, disk_limit, pcm_limit):
    limits = {"tidal_ram_limit_bytes": ram_limit, "tidal_disk_limit_bytes": disk_limit,
              "tidal_pcm_limit_bytes": pcm_limit}
    with _APP_SETTINGS_LOCK:
        if not _write_app_settings({**_APP_SETTINGS, **limits}):
            return False
        _APP_SETTINGS.update(limits)
    return True


def _tidal_storage_settings():
    with _TIDAL_STORAGE_LOCK:
        try:
            used = (_tidal_ram.quiet_disk_used_bytes() if _tidal_ram.ram_daily
                    else _tidal_ram.disk.quota_used_bytes())
            return {"ok": True, "ram_limit_bytes": _tidal_ram.ram_limit, "disk_limit_bytes": _tidal_ram.disk.limit,
                    "pcm_limit_bytes": _tidal_ram.pcm_limit, "disk_used_bytes": used}
        except OSError as error:
            logger.warning("TIDAL storage settings read failed: %s", error)
            return {"ok": False, "error": "save_failed"}


@contextmanager
def _tidal_storage_change_window():
    with _tidal_ram.navigation_lock:
        player = getattr(APP_INSTANCE, "player", None)
        if (_tidal_ram.preparation is not None or _tidal_ram.starting
                or (player and (player.is_playing() or getattr(player, "prepared_generation", None) is not None))):
            raise tidal_memory.StorageLimitConflict("playback_active")
        with _tidal_ram.quiet_cache_mutation() as disk:
            yield disk


def _tidal_storage_update(payload, *, preview=False):
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "invalid_limits"}
    ram_limit, disk_limit = payload.get("ram_limit_bytes"), payload.get("disk_limit_bytes")
    if (type(ram_limit) is not int or type(disk_limit) is not int
            or not 0 < ram_limit <= sys.maxsize or not 0 <= disk_limit <= sys.maxsize):
        return 400, {"ok": False, "error": "invalid_limits"}
    with _TIDAL_STORAGE_LOCK:
        # Older remotes only submit the shared RAM and disk limits.
        pcm_limit = payload.get("pcm_limit_bytes", _tidal_ram.pcm_limit)
        if type(pcm_limit) is not int or pcm_limit not in tidal_memory.PCM_LIMITS:
            return 400, {"ok": False, "error": "invalid_limits"}
        context = (_tidal_ram.ram_limit, ram_limit, _tidal_ram.pcm_limit, pcm_limit)
        try:
            with (_tidal_storage_change_window() if _tidal_ram.ram_daily else nullcontext(_tidal_ram.disk)) as disk:
                if preview:
                    planned = disk.preview_limit(disk_limit, context)
                    return 200, {"ok": True, "requested_ram_limit_bytes": ram_limit,
                                 "requested_disk_limit_bytes": disk_limit,
                                 "requested_pcm_limit_bytes": pcm_limit, **planned}
                applied = disk.apply_limit(disk_limit, context, payload.get("preview_token"),
                                            lambda: _persist_tidal_storage_settings(ram_limit, disk_limit, pcm_limit))
            _tidal_ram.set_ram_limit(ram_limit)
            _tidal_ram.set_pcm_limit(pcm_limit)
            return 200, {"ok": True, "ram_limit_bytes": ram_limit, "disk_limit_bytes": disk_limit,
                         "pcm_limit_bytes": pcm_limit, **applied}
        except tidal_memory.StorageLimitConflict as error:
            return 409, {"ok": False, "error": str(error)}
        except OSError as error:
            logger.warning("TIDAL storage settings update failed: %s", error)
            return 500, {"ok": False, "error": "save_failed"}


def _recommended_audio_outputs_only():
    with _APP_SETTINGS_LOCK:
        value = _APP_SETTINGS.get("recommended_audio_outputs_only", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


def _audio_device_filter_state():
    with _APP_SETTINGS_LOCK:
        raw_acknowledged_version = _APP_SETTINGS.get(
            "other_audio_outputs_warning_version", 0
        )
        raw_acknowledged_at = _APP_SETTINGS.get(
            "other_audio_outputs_acknowledged_at", 0
        )
    try:
        acknowledged_version = int(raw_acknowledged_version or 0)
    except Exception:
        acknowledged_version = 0
    try:
        acknowledged_at = int(raw_acknowledged_at or 0)
    except Exception:
        acknowledged_at = 0
    return {
        "recommended_only": _recommended_audio_outputs_only(),
        "warning_version": _OTHER_AUDIO_OUTPUT_WARNING_VERSION,
        "acknowledged_warning_version": acknowledged_version,
        "acknowledged_at": acknowledged_at,
    }


def _set_recommended_audio_outputs_only(
    enabled,
    warning_acknowledged=False,
    warning_version=None,
):
    if not isinstance(enabled, bool):
        raise ValueError("recommended_only must be true or false.")
    if not enabled:
        try:
            acknowledged_version = int(warning_version or 0)
        except Exception:
            acknowledged_version = 0
        if warning_acknowledged is not True:
            raise ValueError(
                "The Volume Safety warning must be accepted before showing Other outputs."
            )
        if acknowledged_version != _OTHER_AUDIO_OUTPUT_WARNING_VERSION:
            raise ValueError("The current Volume Safety warning must be accepted.")

    with _APP_SETTINGS_LOCK:
        _APP_SETTINGS["recommended_audio_outputs_only"] = enabled
        if not enabled:
            _APP_SETTINGS[
                "other_audio_outputs_warning_version"
            ] = _OTHER_AUDIO_OUTPUT_WARNING_VERSION
            _APP_SETTINGS["other_audio_outputs_acknowledged_at"] = int(time.time())
    _save_app_settings()
    logger.info(
        "Audio output visibility changed: recommended_only=%s warning_version=%s",
        enabled,
        _OTHER_AUDIO_OUTPUT_WARNING_VERSION if not enabled else "unchanged",
    )
    return _audio_device_filter_state()


def _playlist_maintenance_settings_state():
    return {"provider": "tidal", "effective_provider": "tidal" if _tidal_login_snapshot() else None}


def _provider_radio_visibility_settings():
    return {"show_tidal_radio": True, "show_qobuz_radio": False}


# =========================================================================
# Queue persistence
# =========================================================================

_queue_save_lock = threading.Lock()


class _QueueOccurrence(str):
    """A queue occurrence with the same public value as its track ID."""

    def __new__(cls, track_id, token=None):
        track = super().__new__(cls, track_id)
        track.token = token if token is not None else uuid.uuid4().hex
        return track


class _ManualQueueTrack(_QueueOccurrence):
    """Only manually added tracks survive a collection replacement."""


def _queue_manual_occurrences(queue):
    return {str(index): track.token for index, track in enumerate(queue) if isinstance(track, _ManualQueueTrack)}


def _restore_queue_occurrences(tracks, manual_occurrences):
    markers = manual_occurrences if isinstance(manual_occurrences, dict) else {}
    for index, track in enumerate(tracks):
        token = markers.get(str(index))
        if isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token):
            yield _ManualQueueTrack(str(track), token)
        else:
            yield str(track)


def save_queue(*, notify=True, update_prefetch=True, reconcile_preparation=True, flush=False):
    """Publish queue changes and save the persistent snapshot at the configured time."""
    if notify:
        _publish_tidal_playback_change("queue")
    if update_prefetch:
        if _tidal_ram.ram_daily:
            backend = getattr(APP_INSTANCE, "backend", None)
            if backend is not None:
                request = _tidal_ram.preparation
                index = _tidal_memory_target_index(request) if request else None
                _tidal_ram.retain_lookahead(backend, tuple(t for _, t in _tidal_memory_next_targets(index)))
        else:
            _tidal_ram.request_prefetch()
    if reconcile_preparation and _tidal_ram.preparation:
        GLib.idle_add(_tidal_memory_reconcile_next)
    if _tidal_ram.ram_daily and not flush:
        return None

    def _save():
        with _queue_save_lock:
            _save_snapshot()

    def _save_snapshot():
        try:
            os.makedirs(os.path.dirname(_QUEUE_FILE), exist_ok=True)
            with _QUEUE_LOCK:
                data = {
                    "queue":          list(PLAY_QUEUE),
                    "queue_index":    QUEUE_INDEX,
                    "repeat_mode":    REPEAT_MODE,
                    "shuffle_on":     SHUFFLE_ON,
                    "original_queue": list(ORIGINAL_QUEUE),
                    "meta_cache":     dict(PLAY_QUEUE_META_CACHE),
                }
                for key, queue in (("manual_queue", PLAY_QUEUE), ("manual_original_queue", ORIGINAL_QUEUE)):
                    occurrences = _queue_manual_occurrences(queue)
                    if occurrences:
                        data[key] = occurrences
            tmp = _QUEUE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, _QUEUE_FILE)
        except Exception as e:
            logger.warning("save_queue failed: %s", e)
    if flush:
        return _save()
    t = threading.Thread(target=_save, daemon=True)
    t.start()
    return t


def load_queue():
    """Restore queue state from disk on startup.
    Playback does NOT auto-resume (Option A). The user navigates to the
    queue view and taps a track to resume."""
    global PLAY_QUEUE, QUEUE_INDEX, REPEAT_MODE, SHUFFLE_ON, ORIGINAL_QUEUE
    global PLAY_QUEUE_META_CACHE
    try:
        if not os.path.exists(_QUEUE_FILE):
            return
        with open(_QUEUE_FILE, "r") as f:
            data = json.load(f)
        PLAY_QUEUE.clear()
        PLAY_QUEUE.extend(_restore_queue_occurrences(data.get("queue", []), data.get("manual_queue")))
        QUEUE_INDEX = int(data.get("queue_index", 0))
        if QUEUE_INDEX >= len(PLAY_QUEUE):
            QUEUE_INDEX = max(0, len(PLAY_QUEUE) - 1)
        REPEAT_MODE = data.get("repeat_mode", "off")
        SHUFFLE_ON  = bool(data.get("shuffle_on", False))
        ORIGINAL_QUEUE.clear()
        ORIGINAL_QUEUE.extend(
            _restore_queue_occurrences(data.get("original_queue", []), data.get("manual_original_queue"))
        )
        PLAY_QUEUE_META_CACHE.clear()
        PLAY_QUEUE_META_CACHE.update(data.get("meta_cache", {}))
        logger.info("Queue restored: %d tracks, index %d", len(PLAY_QUEUE), QUEUE_INDEX)
    except Exception as e:
        logger.warning("load_queue failed: %s", e)


def _reset_startup_playback_state():
    """Clear transient playback state after restoring persistent queue/settings."""
    global PLAYBACK_START_TIME
    global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID, PAUSED_PIPELINE_RELEASED
    global LAST_STATE, LAST_STATE_TIME

    try:
        player = APP_INSTANCE.player if APP_INSTANCE is not None else None
        if player is not None and hasattr(player, "stop"):
            player.stop()
    except Exception as e:
        logger.debug("startup player.stop() failed: %s", e)

    CURRENT_CONTEXT.update({
        "track_id": None,
        "title": "",
        "artist": "",
        "artist_id": None,
        "cover": None,
        "duration": 0,
        "album": None,
        "album_id": None,
        "context_title": None,
        "context_type": None,
        "context_id": None,
    })
    PLAYBACK_START_TIME = None
    PAUSED_PLAYBACK_POSITION = 0.0
    PAUSED_PLAYBACK_TRACK_ID = None
    PAUSED_PIPELINE_RELEASED = False
    LAST_STATE = None
    LAST_STATE_TIME = 0
    CURRENT_STREAM_INFO.clear()
    CURRENT_STREAM_INFO.update({
        "sample_rate": None,
        "bit_depth": None,
        "codec": None,
    })
    logger.info("Startup playback state reset: queue preserved, playback idle")


def _queue_entry_identity_locked(index):
    """Identify a marked occurrence by token or another occurrence by rank."""
    track = PLAY_QUEUE[index]
    if isinstance(track, _QueueOccurrence):
        return track, 1
    occurrence = sum(item == track and not isinstance(item, _QueueOccurrence) for item in PLAY_QUEUE[:index + 1])
    return track, occurrence


def _queue_current_identity_locked():
    if 0 <= QUEUE_INDEX < len(PLAY_QUEUE):
        return _queue_entry_identity_locked(QUEUE_INDEX)
    return None


def _queue_find_identity_index_locked(queue, identity, *, fallback_to_cursor=True):
    if not identity:
        return 0
    current_id, occurrence = identity
    seen = 0
    fallback = None
    for idx, tid in enumerate(queue):
        if isinstance(current_id, _QueueOccurrence):
            if isinstance(tid, _QueueOccurrence) and tid.token == current_id.token:
                return idx
            continue
        if isinstance(tid, _QueueOccurrence) or tid != current_id:
            continue
        if fallback is None:
            fallback = idx
        seen += 1
        if seen == occurrence:
            return idx
    if fallback_to_cursor and fallback is not None:
        return fallback
    return min(QUEUE_INDEX, max(0, len(queue) - 1)) if fallback_to_cursor else -1


def _queue_same_occurrences(left, right):
    return left == right and all(getattr(a, "token", None) == getattr(b, "token", None)
                                 for a, b in zip(left, right))


def _queue_mark_duplicates_locked():
    """Pair equal rows by rank before any shuffle can change their rank."""
    from collections import Counter, deque

    _queue_ensure_canonical_locked()
    counts = Counter(row for row in ORIGINAL_QUEUE if not isinstance(row, _QueueOccurrence))
    repeated = {row: deque() for row, count in counts.items() if count > 1}
    if not repeated:
        return
    for index, row in enumerate(ORIGINAL_QUEUE):
        if row in repeated and not isinstance(row, _QueueOccurrence):
            # Ordinary duplicates need only an in-memory identity.
            ORIGINAL_QUEUE[index] = _QueueOccurrence(row, object())
            repeated[row].append(ORIGINAL_QUEUE[index])
    for index, row in enumerate(PLAY_QUEUE):
        if repeated.get(row) and not isinstance(row, _QueueOccurrence):
            PLAY_QUEUE[index] = repeated[row].popleft()


def _queue_install_order_locked(rows):
    """Remap the pending occurrence in the same critical section as the queue."""
    request = _tidal_ram.preparation
    index = _tidal_memory_target_index_locked(request) if request else -1
    pending = _queue_entry_identity_locked(index) if index >= 0 else None
    PLAY_QUEUE[:] = rows
    if pending and _tidal_ram.preparation is request:
        request.index = _queue_find_identity_index_locked(PLAY_QUEUE, pending, fallback_to_cursor=False)


def _queue_remap_index_locked(identity):
    global QUEUE_INDEX
    if not PLAY_QUEUE:
        QUEUE_INDEX = 0
        return
    QUEUE_INDEX = _queue_find_identity_index_locked(PLAY_QUEUE, identity)


def _queue_ensure_canonical_locked():
    if not ORIGINAL_QUEUE or not PLAY_QUEUE:
        ORIGINAL_QUEUE.clear()
        ORIGINAL_QUEUE.extend(PLAY_QUEUE)


def _queue_group_key_locked(track_id):
    meta = PLAY_QUEUE_META_CACHE.get(str(track_id), {}) or {}
    context_id = str(meta.get("context_id") or "").strip().lower()
    album_id = str(meta.get("album_id") or "").strip().lower()
    album = str(meta.get("album") or "").strip().lower()
    artist = str(meta.get("album_artist") or meta.get("artist") or "").strip().lower()
    source = _queue_item_source(track_id, meta)
    return album_id or context_id or (artist + "\0" + album if album else "") or source


def _queue_shuffle_score_locked(candidate):
    """Score only severe album/context clumps; lower is better."""
    if len(candidate) < 6:
        return 0
    group_keys = [_queue_group_key_locked(tid) for tid in candidate]
    group_count = len(set(group_keys))
    if group_count <= 1:
        return 0

    hard_run_limit = 5 if len(candidate) >= 18 else 4
    score = 0

    run_len = 1
    for idx in range(1, len(group_keys)):
        if group_keys[idx] == group_keys[idx - 1]:
            run_len += 1
            if run_len >= hard_run_limit:
                score += (run_len - hard_run_limit + 1) ** 2
        else:
            run_len = 1

    block_window = min(10, max(6, len(candidate) // 2))
    if len(group_keys) >= block_window:
        block_limit = block_window - 1
        for start in range(0, len(group_keys) - block_window + 1):
            counts = {}
            for key in group_keys[start:start + block_window]:
                counts[key] = counts.get(key, 0) + 1
            max_count = max(counts.values())
            if max_count >= block_limit:
                score += (max_count - block_limit + 1) * 2

    return score


def _queue_smart_shuffle_locked(track_ids):
    """Use true random order unless it has extreme album/context clumps."""
    base = list(track_ids)
    count = len(base)
    if count < 6:
        random.shuffle(base)
        return base

    attempts = max(10, min(30, count))
    best = None
    for attempt in range(attempts):
        candidate = list(base)
        random.shuffle(candidate)
        score = _queue_shuffle_score_locked(candidate)
        if score == 0:
            return candidate
        if best is None or score < best[0] or (score == best[0] and random.random() < 0.35):
            best = (score, candidate)
        # Keep the first few attempts especially random; only fall back to the
        # least-severe clump if every candidate violates the loose guardrails.
        if attempt >= 4 and best and best[0] <= 1 and random.random() < 0.35:
            return best[1]
    return best[1] if best else base


def _queue_without_identity_locked(queue, identity):
    items = list(queue)
    if not identity:
        return items
    idx = _queue_find_identity_index_locked(items, identity)
    if 0 <= idx < len(items):
        items.pop(idx)
    return items


def _queue_shuffle_from_canonical_locked(identity=None):
    """Build the active visible/playback queue from canonical order."""
    global QUEUE_INDEX
    _queue_mark_duplicates_locked()
    _queue_install_order_locked(_queue_smart_shuffle_locked(ORIGINAL_QUEUE))
    QUEUE_INDEX = 0


def _queue_shuffle_future_after_current_locked(identity, manual_count=0):
    global QUEUE_INDEX
    if not identity:
        _queue_shuffle_from_canonical_locked(identity)
        return
    _queue_mark_duplicates_locked()
    future = PLAY_QUEUE[QUEUE_INDEX + 1:] if 0 <= QUEUE_INDEX < len(PLAY_QUEUE) else []
    _queue_install_order_locked([PLAY_QUEUE[QUEUE_INDEX]] + future[:manual_count]
                                + _queue_smart_shuffle_locked(future[manual_count:]))
    QUEUE_INDEX = 0


def _queue_restore_canonical_locked(identity=None, keep_current_boundary=False):
    global QUEUE_INDEX
    _queue_ensure_canonical_locked()
    if keep_current_boundary and identity:
        orig_idx = _queue_find_identity_index_locked(ORIGINAL_QUEUE, identity)
        future = list(ORIGINAL_QUEUE[orig_idx + 1:]) if 0 <= orig_idx < len(ORIGINAL_QUEUE) else []
        _queue_install_order_locked([identity[0]] + future)
        QUEUE_INDEX = 0
        return
    _queue_install_order_locked(ORIGINAL_QUEUE)
    QUEUE_INDEX = 0


def _queue_remove_active_index_locked(index):
    """Remove one queue item and report whether it was the current item.

    Caller must hold _QUEUE_LOCK.
    """
    global QUEUE_INDEX
    if not (0 <= index < len(PLAY_QUEUE)):
        return False
    removed_current = index == QUEUE_INDEX
    if _queue_same_occurrences(ORIGINAL_QUEUE, PLAY_QUEUE):
        ORIGINAL_QUEUE.pop(index)
    else:
        identity = _queue_entry_identity_locked(index)
        original_index = _queue_find_identity_index_locked(ORIGINAL_QUEUE, identity, fallback_to_cursor=False)
        if original_index >= 0:
            ORIGINAL_QUEUE.pop(original_index)
    pending = _tidal_ram.preparation
    if pending and pending.index >= index:
        pending.index = -1 if pending.index == index else pending.index - 1
    PLAY_QUEUE.pop(index)
    if not PLAY_QUEUE:
        QUEUE_INDEX = 0
    elif index < QUEUE_INDEX:
        QUEUE_INDEX -= 1
    elif removed_current:
        QUEUE_INDEX = max(0, min(index, len(PLAY_QUEUE) - 1))
    return removed_current


def _queue_remove_active_indices_locked(indices):
    for idx in sorted(set(indices), reverse=True):
        _queue_remove_active_index_locked(idx)


def _clear_queue_preserving_current():
    """Retain only the selected queue item without touching its transport."""
    global QUEUE_INDEX, _QUEUE_REORDER_REVISION, _TIDAL_CURSOR_PUBLICATION_REVISION
    with _tidal_ram.navigation_lock, _TIDAL_CURSOR_PUBLICATION_LOCK:
        player = getattr(APP_INSTANCE, "player", None)
        context = _status_playback_context(player)
        with _tidal_ram.state_lock, _QUEUE_LOCK:
            request = _tidal_ram.preparation
            pending_index = _tidal_memory_target_index_locked(request) if request else -1
            current_id = str(context.get("current_track_id") or "")
            current_selected = (context.get("current_track_valid") and 0 <= QUEUE_INDEX < len(PLAY_QUEUE)
                                and current_id == str(PLAY_QUEUE[QUEUE_INDEX]))
            generation = _tidal_ram.active_prepared_generation
            active = _tidal_ram.active_audio
            confirmed_output = context.get("source") != "tidal" or (
                generation is not None and generation == getattr(player, "prepared_generation", None)
                and active is not None and active.selection[0] == current_id
            )
            playing_current = current_selected and context.get("playback_state") == "playing" and confirmed_output
            keep_request = pending_index >= 0 and not playing_current
            cancel_request = pending_index >= 0 and playing_current
            if keep_request:
                retained = [PLAY_QUEUE[pending_index]]
            else:
                retained = [PLAY_QUEUE[QUEUE_INDEX]] if current_selected else []

            changed = cancel_request or PLAY_QUEUE != retained or ORIGINAL_QUEUE != retained or QUEUE_INDEX != 0
            if changed:
                meta = {key: PLAY_QUEUE_META_CACHE[key] for key in retained if key in PLAY_QUEUE_META_CACHE}
                PLAY_QUEUE[:] = retained
                ORIGINAL_QUEUE[:] = retained
                PLAY_QUEUE_META_CACHE.clear()
                PLAY_QUEUE_META_CACHE.update(meta)
                QUEUE_INDEX = 0
                if keep_request:
                    request.index = 0
                elif cancel_request:
                    _tidal_ram._cancel_preparation_locked()
                failure = _tidal_ram.failed_handoff
                if failure:
                    if retained == [failure.get("track_id")]:
                        failure["index"] = 0
                    else:
                        _tidal_ram.failed_handoff = None
                _QUEUE_REORDER_REVISION += 1
                _TIDAL_CURSOR_PUBLICATION_REVISION += 1
            version = _queue_order_version_locked()
    if changed:
        save_queue(notify=False)
        _publish_tidal_playback_change("queue-cleared", queue_version=version)
    return {"ok": True, "queue_index": 0, "queue_length": len(retained), "queue_version": version}


def _queue_order_version_locked(cursor=None):
    # Reorders use the live cursor. A row click can validate the same order
    # against its rendered cursor, allowing another tap across track commit.
    if cursor is None:
        cursor = QUEUE_INDEX
    order = json.dumps((PLAY_QUEUE, cursor, REPEAT_MODE, SHUFFLE_ON, _QUEUE_REORDER_REVISION),
                       separators=(",", ":"))
    fingerprint = blake2s(order.encode(), digest_size=16).hexdigest()
    return _playback_status_events.sample().epoch + ":" + fingerprint


def _queue_row_snapshot_matches_locked(snapshot):
    if snapshot is None:
        return True           # Existing clients send an absolute index.
    cursor, _, version = snapshot.partition(":")
    try:
        return version == _queue_order_version_locked(int(cursor))
    except ValueError:
        return False


def _queue_index_after_move(index, source, destination):
    if index == source:
        return destination
    if source < index <= destination:
        return index - 1
    if destination <= index < source:
        return index + 1
    return index


def _queue_move_upcoming_index_locked(from_index, to_index):
    """Move one future queue item without changing the active item.

    Caller must hold _QUEUE_LOCK. Both indexes are absolute PLAY_QUEUE
    indexes and must remain strictly after QUEUE_INDEX.
    """
    src = int(from_index)
    dst = int(to_index)
    if not (0 <= src < len(PLAY_QUEUE) and 0 <= dst < len(PLAY_QUEUE)):
        raise ValueError("queue index out of range")
    if src <= QUEUE_INDEX or dst <= QUEUE_INDEX:
        raise ValueError("only upcoming queue items can be reordered")
    if src == dst:
        return False

    previous_active_order = list(PLAY_QUEUE)
    moved_id = PLAY_QUEUE.pop(src)
    PLAY_QUEUE.insert(dst, moved_id)

    # When canonical and active order already match, mirror the exact move.
    # If shuffle or another queue transform made them diverge, the user's
    # visible manual order becomes canonical so refresh/shuffle-off cannot
    # silently undo it.
    if _queue_same_occurrences(ORIGINAL_QUEUE, previous_active_order):
        original_moved_id = ORIGINAL_QUEUE.pop(src)
        ORIGINAL_QUEUE.insert(dst, original_moved_id)
    else:
        ORIGINAL_QUEUE[:] = PLAY_QUEUE
    return True


def _resolve_now_playing_tidal_album():
    """Resolve a confident TIDAL album for the active Now Playing item.

    The frontend treats available=False as invisibility: no disabled action,
    no approximate link and no fallback to a loosely related album.
    """
    if not _tidal_login_snapshot():
        return {"available": False, "reason": "tidal_logged_out"}

    app = APP_INSTANCE
    player = getattr(app, "player", None) if app else None
    if not app or not player:
        return {"available": False, "reason": "player_unavailable"}

    playback = _status_playback_context(player)
    if not playback.get("current_track_valid"):
        return {"available": False, "reason": "no_active_track"}

    source = str(playback.get("source") or "").strip().lower()
    context = playback.get("context") or {}

    if source == "tidal":
        album_id = str(context.get("album_id") or "").strip()
        if not album_id:
            return {"available": False, "source": "tidal", "reason": "album_id_unavailable"}
        return {
            "available": True,
            "source": "tidal",
            "album_id": album_id,
            "album_title": str(context.get("album") or "").strip(),
            "album_artist": str(context.get("artist") or "").strip(),
            "album_cover": str(context.get("cover") or "").strip(),
            "confidence": "direct",
        }

    return {"available": False, "source": source, "reason": "unsupported_source"}


def _resolve_now_playing_album_destinations():
    player = getattr(APP_INSTANCE, "player", None)
    if not player:
        result = {"available": False, "reason": "player_unavailable"}
        source = ""
    else:
        playback = _status_playback_context(player)
        source = playback.get("source") or ""
        if not playback.get("current_track_valid"):
            result = {"available": False, "reason": "no_active_track"}
        else:
            try:
                result = _resolve_now_playing_tidal_album()
            except Exception as exc:
                logger.info("TIDAL album resolution failed: %s", exc)
                result = {"available": False, "reason": "provider_error"}
    return {"available": result.get("available") is True, "source": source,
            "tidal": {**result, "provider": "tidal"}}


class HeadlessApp:

    MODE_LOOP    = PlayMode.LOOP
    MODE_ONE     = PlayMode.ONE
    MODE_SHUFFLE = PlayMode.SHUFFLE
    MODE_SMART   = PlayMode.SMART

    # AlsaMmapRealtimePriority -- string label default + map (matches 1.8.0)
    ALSA_MMAP_REALTIME_PRIORITY_DEFAULT = AlsaMmapRealtimePriority.DEFAULT_LABEL
    ALSA_MMAP_REALTIME_PRIORITY_MAP     = AlsaMmapRealtimePriority.MAP

    ALSA_LATENCY_BUFFER_MS_DEFAULT  = 100
    ALSA_LATENCY_TARGET_MS_DEFAULT  = 10

    # AudioLatency map (matches 1.8.0)
    LATENCY_MAP = AudioLatency.MAP

    def on_next_track(self):              logger.info("Track ended")
    def _schedule_cache_maintenance(self):pass
    def _account_scope_from_backend_user(self): return "guest"
    def _apply_account_scope(self, force=False): pass
    def _detect_app_version(self):        return "headless-dev"
    def on_output_state_transition(self, *a): pass
    def record_diag_event(self, *a):      pass
    def set_diag_health(self, *a):        pass
    def show_output_notice(self, *a):     pass


def filtered_rust_event(event):
    global LAST_STATE, LAST_STATE_TIME
    if not isinstance(event, dict):
        return
    state = event.get("state")
    if not state:
        return
    now = time.time()
    if LAST_STATE == "Paused" and state == "Playing":
        if now - LAST_STATE_TIME < 1:
            return
    LAST_STATE      = state
    LAST_STATE_TIME = now
    logger.info("Rust audio event state: %s", state)


def parse_quality_from_log(q):
    try:
        m = re.search(r"(\d+)bit/(\d+)Hz", q)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return None, None


def _playback_audio_output_ready():
    """Return True when the selected DAC/output is already held for playback."""
    player = APP_INSTANCE.player if APP_INSTANCE is not None else None
    if player is None:
        return False
    try:
        return bool(getattr(player, "exclusive_lock_mode", False))
    except Exception:
        return False


def _ensure_audio_output_for_playback(reason="playback"):
    """Auto-lock the currently selected DAC before user-initiated playback.

    This keeps Release DAC as an explicit handoff action, but removes the
    need to manually press Exclusive Mode before starting TIDAL Extreme playback.
    The actual output application still goes through configure_audio().
    """
    _reresolve_saved_audio_output_binding()
    _require_audio_output_for_playback(reason)
    session = getattr(APP_INSTANCE, "session_host", None)

    def bound():
        player = APP_INSTANCE.player
        return (player.current_driver == ALSA_DRIVER and player.current_device_id == ALSA_DEVICE
                and player.output_state == "active" and not player.output_error)

    if _playback_audio_output_ready() and (session is None or bound()):
        return False
    logger.info("Auto-locking DAC before %s: driver=%s device=%s",
                reason, ALSA_DRIVER, ALSA_DEVICE)
    if configure_audio() is False:
        if not _native_audio_allowed(
            "output_claim",
            source="ensure-audio-output",
        ):
            raise AudioOutputUnavailable(
                _NATIVE_PLAYBACK_BLOCKED,
                error_code=_NATIVE_PLAYBACK_BLOCKED,
            )
        raise AudioOutputUnavailable("selected audio output claim failed")
    if session is not None and not bound():
        raise AudioOutputUnavailable("selected audio output not confirmed")
    return True


def _lyrics_payload_from_text(raw):
    text_value = str(raw or "").strip()
    if not text_value:
        return {"error": "no_lyrics"}
    if text_value.startswith("[") and "]" in text_value:
        lines = []
        for line in text_value.splitlines():
            line = line.strip()
            if not line:
                continue
            tags = re.findall(r'\[(\d+):(\d+(?:\.\d+)?)\]', line)
            text = re.sub(r'\[\d+:\d+(?:\.\d+)?\]', '', line).strip()
            for m, s in tags:
                ms = int(m) * 60000 + int(float(s) * 1000)
                lines.append({"ms": ms, "text": text})
        lines.sort(key=lambda x: x["ms"])
        lines = [line for line in lines if line["text"]]
        if lines:
            return {"synced": True, "lines": lines}
    return {"synced": False, "text": text_value}


def play_queue_index(
    index,
    _audio_ready=False,
    _resume_position=0.0,
    _tidal_resolution=None,
    _memory_request=None,
    _tidal_skipped_track_ids=None,
    _tidal_output_configured=False,
    _tidal_expected_selection=None,
):
    if _memory_request is not None and _tidal_ram.preparation is not _memory_request:
        return False
    # A worker completion re-enters on the GLib main loop. Reject it before
    # touching playback state when a newer user action has superseded it.
    if _tidal_resolution is not None:
        token, expected_index, expected_track_id = _tidal_resolution[:3]
        if not _tidal_stream_resolution_matches(
            token,
            expected_index,
            expected_track_id,
        ):
            logger.info(
                "Discarding superseded TIDAL resolution before playback: "
                "token=%s index=%s track_id=%s",
                token,
                expected_index,
                expected_track_id,
            )
            return False
    global PLAY_QUEUE, QUEUE_INDEX, CURRENT_STREAM_INFO
    global PLAYBACK_START_TIME
    global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID
    with _QUEUE_LOCK:
        if _memory_request:
            index = _tidal_memory_target_index_locked(_memory_request)
        if not 0 <= index < len(PLAY_QUEUE):
            logger.info("Queue finished")
            return False
        track_id = PLAY_QUEUE[index]
        queue_meta = PLAY_QUEUE_META_CACHE.get(str(track_id), {}) or {}
    if _queue_item_source(track_id, queue_meta) != "tidal":
        return False
    _MAINTENANCE_PAUSE.clear()
    if _tidal_resolution is None and _memory_request is None:
        _cancel_tidal_eos_watchdog()
        _memory_request = _tidal_ram.begin_preparation(
            index, track_id, defer_queue_index=callable(getattr(APP_INSTANCE.player, "set_prepared_output_config", None)),
            skipped_track_ids=_tidal_skipped_track_ids, only_if_idle=_tidal_skipped_track_ids is not None,
            expected_selection=_tidal_expected_selection,
        )
        if _memory_request is None:
            return False
        _memory_request.resume_position = float(_resume_position or 0)
        _publish_tidal_preparing(_memory_request)

    if not _audio_ready:
        try:
            audio_configured = _ensure_audio_output_for_playback(
                "queue playback"
            )
        except AudioOutputUnavailable:
            return False
        if audio_configured:
            logger.info(
                "Audio-ready wait: "
                "index=%s delay_ms=1500",
                index,
            )
            GLib.timeout_add(
                1500,
                lambda: play_queue_index(
                    index,
                    _audio_ready=True,
                    _resume_position=_resume_position,
                    _memory_request=_memory_request,
                ),
            )
            return False
    else:
        try:
            _require_audio_output_for_playback("queue playback")
        except AudioOutputUnavailable:
            return False

    deferred_cursor = _memory_request is not None and _memory_request.defer_queue_index
    if not deferred_cursor:
        QUEUE_INDEX = index

    backend     = APP_INSTANCE.backend
    player      = APP_INSTANCE.player
    set_output_mode = getattr(player, "set_prepared_output_config", None)
    output_policy = callable(set_output_mode)
    cached_prepared = _memory_request.cached_prepared
    verified_prepared = cached_prepared or _memory_request.parked_prepared
    handoff_attempted = False
    try:
        if verified_prepared and (not _tidal_ram.prepared_request_current(backend, _memory_request)
                                  or _tidal_memory_output_fault(player, track_id)):
            raise tidal_memory.CachedPreparedUnavailable()
        if _tidal_resolution is None:
            expected_index = int(index)
            expected_track_id = str(track_id)
            # Clear can retire a queued preparation while the outgoing PCM is still playing.
            with _tidal_ram.navigation_lock:
                if _tidal_ram.preparation is not _memory_request:
                    return False
                token = _begin_tidal_stream_resolution(expected_index, expected_track_id)
                if _tidal_ram.ram_daily:
                    player.stop()
                    if player.is_playing() or getattr(player, "output_error", None):
                        _tidal_memory_publish_handoff_fault(_memory_request, player, "previous_output_not_stopped")
                        return False
                    record_phase("output_stopped", expected_track_id)
                elif player.is_playing():
                    player.pause()
            if output_policy and (_tidal_ram.ram_daily or not player.supports_prepared_output_mode()):
                prefs = _playback_output_preferences()
                reason = None
                if not player.supports_prepared_output_mode():
                    reason = "unsupported_mode_abi"
                elif not set_output_mode(prefs["mode"], prefs["buffer_ms"], prefs["period_ms"]):
                    reason = "output_mode_rejected"
                if reason:
                    player.reject_prepared_output(prefs["mode"], reason)
                    _tidal_memory_publish_handoff_fault(_memory_request, player, player.output_error)
                    return False
            _tidal_ram.prepare_direct = getattr(player, "can_load_prepared_pcm", None)
            _tidal_ram.prepare_direct_format = getattr(player, "can_load_prepared_pcm_format", None)
            _tidal_memory_retain_nearby(backend, index)
            network_generation = _tidal_ram.network_generation
            inherited_generation = _memory_request.network_wait_generation
            if _memory_request.token is None and inherited_generation is not None:
                # A replacement can use the interrupted selection's restoration once.
                network_generation = inherited_generation
            _memory_request.token = token

            def retry_after_network_restore():
                if _tidal_ram.preparation is _memory_request:
                    target = _tidal_memory_target_index(_memory_request)
                    if target >= 0:
                        return play_queue_index(target, _resume_position=_resume_position,
                                                _memory_request=_memory_request)
                return False

            def retry_after_pcm_release():
                global PAUSED_PIPELINE_RELEASED
                target = _tidal_memory_target_index(_memory_request)
                if target < 0 or not _tidal_ram.retire_paused_output(player, _memory_request):
                    return False
                PAUSED_PIPELINE_RELEASED = True
                play_queue_index(target, _resume_position=_resume_position, _memory_request=_memory_request)
                return True

            def _resolve_tidal_stream():
                session = getattr(backend, "session", None)
                resolved_track = None
                resolved_uri = None
                resolved_audio = None
                resolution_error = None
                quiet_plan = None

                def current():
                    return _tidal_ram.preparation is _memory_request and (
                        _memory_request.defer_queue_index or
                        _tidal_stream_resolution_matches(token, expected_index, expected_track_id)
                    )

                try:
                    if queue_meta.get("playable") is False:
                        raise tidal_memory.CatalogTrackUnavailable("Track marked unavailable")
                    if _tidal_ram.ram_daily:
                        target = _tidal_memory_target_index(_memory_request)
                        targets = tuple(t for _, t in _tidal_memory_next_targets(target))
                        quiet_plan = _tidal_ram.plan_lookahead(backend, targets, current, track_id=track_id)
                    if cached_prepared:
                        resolved_audio = cached_prepared.audio
                    elif _memory_request.replacement is not None:
                        resolved_audio = _tidal_ram.resolve(backend, track_id, current, quiet_plan=quiet_plan,
                                                           request=_memory_request)
                    elif _tidal_ram.ram_daily:
                        resolved_audio = _tidal_ram.resolve(backend, track_id, current, quiet_plan=quiet_plan)
                    else:
                        resolved_audio = _tidal_ram.resolve(backend, track_id, current)
                    resolved_track, resolved_uri = resolved_audio.track, resolved_audio.uri
                except Exception as exc:
                    # Lookahead can fail before resolve takes the one-use offer.
                    # Restoration must resolve again, even on the same request.
                    _memory_request.replacement = None
                    if quiet_plan is not None:
                        record_phase("preparation_aborted", expected_track_id)
                        _tidal_ram.cancel_lookahead(quiet_plan)
                        quiet_plan = None
                    if ((_memory_request.skipped_track_ids is not None or inherited_generation is not None)
                            and tidal_memory.is_network_interruption(exc)):
                        logger.info("Waiting for network before TIDAL track %s", track_id)
                        GLib.idle_add(_tidal_ram.wait_for_network, _memory_request, network_generation,
                                      retry_after_network_restore, GLib.idle_add)
                        return
                    resolution_error = exc

                def finish():
                    if quiet_plan is not None:
                        record_phase("warm_done", expected_track_id)
                    revision = _TIDAL_CURSOR_PUBLICATION_REVISION
                    result = _tidal_memory_complete_and_notify(
                        start_output, resolved_uri, _memory_request,
                        isinstance(resolution_error, tidal_memory.Cancelled),
                        retry_after_pcm_release, resolved_audio, session,
                    )
                    if quiet_plan is not None and (
                        not _memory_request.autoplay or revision == _TIDAL_CURSOR_PUBLICATION_REVISION
                        or getattr(player, "output_error", None)
                    ):
                        record_phase("preparation_aborted", expected_track_id)
                        _tidal_ram.cancel_lookahead(quiet_plan)
                    return result

                def start_output():
                    return play_queue_index(
                        expected_index,
                        _audio_ready=True,
                        _resume_position=_resume_position,
                        _tidal_resolution=(
                            token,
                            expected_index,
                            expected_track_id,
                            resolved_track,
                            resolved_uri,
                            resolution_error,
                            resolved_audio,
                        ),
                        _memory_request=_memory_request,
                        _tidal_output_configured=output_policy and _tidal_ram.ram_daily,
                    )

                def warm_and_finish():
                    record_phase("pcm_ready", expected_track_id)
                    if quiet_plan.deferred:
                        record_phase("warm_begin", expected_track_id)

                    def activate(first_data):
                        if quiet_plan.deferred:
                            # The completion has consumed the resolution token. Only
                            # the committed output may start a new SDK request.
                            generation = getattr(player, "prepared_generation", None)
                            if (APP_INSTANCE.player is not player or APP_INSTANCE.backend is not backend
                                    or not _memory_request.autoplay or _tidal_ram.preparation is not None
                                    or _tidal_ram.active_transport_id != _memory_request.transport_id
                                    or generation is None or _tidal_ram.active_prepared_generation != generation
                                    or getattr(player, "output_error", None) or _tidal_ram.failed_handoff
                                    or not resolved_audio.authorized(backend)):
                                _tidal_ram.cancel_lookahead(quiet_plan)
                                return False
                            targets = tuple(t for _, t in _tidal_memory_next_targets())
                            return _tidal_ram.activate_lookahead(
                                quiet_plan, first_data, handoff=_memory_request, generation=generation, targets=targets,
                            )
                        if (not current() or not _memory_request.autoplay or APP_INSTANCE.backend is not backend):
                            return False
                        index = _tidal_memory_target_index(_memory_request)
                        targets = tuple(t for _, t in _tidal_memory_next_targets(index))
                        _tidal_ram.retain_lookahead(backend, targets)
                        record_phase("warm_begin", expected_track_id)
                        return _tidal_ram.activate_lookahead(quiet_plan, first_data)

                    start_after_warm_download(activate, finish, idle_add=GLib.idle_add,
                                              wait_for_data=not quiet_plan.deferred,
                                              timeout_add=GLib.timeout_add, source_remove=GLib.source_remove)
                    return False

                GLib.idle_add(warm_and_finish if quiet_plan is not None and resolved_uri else finish)

            if cached_prepared and not _tidal_ram.ram_daily:
                _resolve_tidal_stream()
            else:
                threading.Thread(
                    target=_resolve_tidal_stream,
                    name=f"srova-tidal-resolve-{token}",
                    daemon=True,
                ).start()
            return False

        (
            token,
            expected_index,
            expected_track_id,
            track,
            uri,
            resolution_error,
            resolved_audio,
        ) = _tidal_resolution

        # Recheck immediately before applying the resolved stream. Consuming
        # the token also prevents an accidental duplicate completion.
        if not _tidal_stream_resolution_matches(
            token,
            expected_index,
            expected_track_id,
            consume=True,
        ):
            logger.info(
                "Discarding superseded TIDAL resolution at playback handoff: "
                "token=%s index=%s track_id=%s",
                token,
                expected_index,
                expected_track_id,
            )
            return False

        if isinstance(resolution_error, (tidal_memory.CatalogTrackUnavailable, tidal_memory.AudioCapacityError)):
            result = _handle_tidal_queue_issue(_memory_request, index, resolution_error)
            if deferred_cursor and _memory_request.skipped_track_ids is None:
                _tidal_memory_publish_queue_cursor(_memory_request, failed=True)
            return result
        if resolution_error is not None:
            raise resolution_error
        # Resolution can sit in the GLib queue through a login or quality change.
        # complete() releases the unclaimed recording when this callback returns.
        if APP_INSTANCE.backend is not backend or not resolved_audio.authorized(backend):
            _tidal_memory_publish_handoff_fault(_memory_request, player, "source_authorization_changed")
            return False
        stream_info = {} if deferred_cursor else CURRENT_STREAM_INFO
        context = {} if deferred_cursor else CURRENT_CONTEXT
        stream_info["sample_rate"] = None
        stream_info["bit_depth"] = None
        stream_info["codec"] = resolved_audio.codec
        try:
            # Prefer the actual stream metadata set by get_stream_url()
            prepared_depth = resolved_audio.pcm.source_bit_depth if resolved_audio.pcm else None
            bd = prepared_depth or resolved_audio.bit_depth or None
            sr = (resolved_audio.pcm.source_rate if resolved_audio.pcm else resolved_audio.sample_rate) or None
            if bd or sr:
                stream_info["bit_depth"] = bd
                stream_info["sample_rate"] = sr
            else:
                # Fallback: parse from audio_quality enum string
                quality = getattr(track, "audio_quality", None)
                if quality:
                    bd, sr = parse_quality_from_log(str(quality))
                    stream_info["bit_depth"] = bd
                    stream_info["sample_rate"] = sr
        except Exception:
            pass
        # Update CURRENT_CONTEXT for multi-device session sync
        # NOTE: No network calls here -- only use data already on the track object
        # to avoid blocking the GLib main loop and breaking auto-advance.
        try:
            context["track_id"] = str(track_id)
            context["title"] = str(getattr(track, "name", "") or "")
            context["duration"] = int(getattr(track, "duration", 0) or 0)
            artist_obj = getattr(track, "artist", None)
            context["artist"] = str(getattr(artist_obj, "name", "") or "") if artist_obj else ""
            context.update(_tidal_track_artist_fields(track))
            # Cover and album info from album object -- no network call
            cover_url = ""
            album_obj = getattr(track, "album", None)
            context["album"] = str(getattr(album_obj, "name", "") or "") if album_obj else ""
            context["album_id"] = str(getattr(album_obj, "id", "") or "") if album_obj else ""
            for attr in ("cover", "image", "squareImage", "imageId"):
                cid = getattr(album_obj, attr, None) if album_obj else None
                if cid and str(cid).strip():
                    token     = str(cid).replace("-", "/")
                    cover_url = ("https://resources.tidal.com/images/"
                                 + token + "/320x320.jpg")
                    break
            if cover_url:
                context["cover"] = cover_url
        except Exception as ce:
            logger.debug("CURRENT_CONTEXT update failed: %s", ce)

        _cancel_idle_release()   # cancel any pending DAC release
        logger.info("Queue playback: %s", uri)
        if output_policy:
            prefs = _playback_output_preferences()
            reason = None
            if not resolved_audio.pcm:
                reason = "prepared_pcm_required"
            elif not _tidal_output_configured and not set_output_mode(prefs["mode"], prefs["buffer_ms"], prefs["period_ms"]):
                reason = "output_mode_rejected"
            if reason:
                player.reject_prepared_output(prefs["mode"], reason)
                _tidal_memory_publish_handoff_fault(_memory_request, player, player.output_error)
                return False
        if resolved_audio.pcm:
            player.hint_source_format(resolved_audio.pcm.source_bit_depth or resolved_audio.bit_depth,
                                      resolved_audio.pcm.source_rate)
        global PAUSED_PIPELINE_RELEASED, TIDAL_DEFERRED_SEEK_ID
        handoff_attempted = deferred_cursor or output_policy
        if verified_prepared:
            loaded = _tidal_ram.load(player, uri, resolved_audio, prepared_request=_memory_request, backend=backend)
        else:
            loaded = _tidal_ram.load(player, uri, resolved_audio, backend=backend)
        if loaded is False:
            raise RuntimeError("Selected TIDAL PCM is unavailable")
        position = max(0.0, float(_resume_position or 0))
        if _tidal_ram.ram_daily and resolved_audio.pcm:
            position = _tidal_memory_playable_position(position, resolved_audio.pcm)
        if position and not _tidal_memory_preroll_at(player, position, _memory_request):
            if _tidal_ram.preparation is _memory_request:
                PAUSED_PLAYBACK_POSITION = position
                PAUSED_PLAYBACK_TRACK_ID = str(track_id)
                PAUSED_PIPELINE_RELEASED = True
                logger.warning("TIDAL could not restore PCM position %.3f; kept paused", position)
            return False
        if _tidal_ram.preparation is not _memory_request:
            return False
        if not deferred_cursor:
            PAUSED_PLAYBACK_POSITION = 0.0
            PAUSED_PLAYBACK_TRACK_ID = None
            TIDAL_DEFERRED_SEEK_ID = None
        if not _tidal_ram.ram_daily:
            targets = _tidal_memory_next_targets(index) if deferred_cursor else _tidal_memory_next_targets()
            _tidal_ram.prefetch(backend, tuple(t for _, t in targets), before_play=True)
        # Serialize the native start and its visible cursor with selection
        # admission. Resolution, loading and SDK prefetch stay outside.
        with _tidal_ram.navigation_lock:
            if (_tidal_ram.preparation is not _memory_request or APP_INSTANCE.player is not player
                    or _tidal_memory_target_index(_memory_request) < 0):
                return False
            if APP_INSTANCE.backend is not backend or not resolved_audio.authorized(backend):
                player.stop()
                _tidal_memory_publish_handoff_fault(_memory_request, player, "source_authorization_changed")
                return False
            if verified_prepared and not _tidal_ram.prepared_request_current(backend, _memory_request, loaded=True):
                player.stop()
                _tidal_memory_publish_handoff_fault(_memory_request, player, "cached_prepared_unavailable")
                return False
            generation = getattr(player, "prepared_generation", None)
            player.play()
            if not deferred_cursor:
                PAUSED_PIPELINE_RELEASED = False
            fault = _tidal_memory_output_fault(player, track_id)
            error = fault[0] if fault else getattr(player, "output_error", None)
            if handoff_attempted and error:
                _tidal_memory_publish_handoff_fault(_memory_request, player, error)
                return False
            if fault:
                return False
            if _tidal_ram.ram_daily:
                record_phase("dac_started", track_id)
            if deferred_cursor and not _tidal_memory_publish_queue_cursor(
                _memory_request, context=context, stream_info=stream_info, position=position,
            ):
                # STOP can still cancel during Play. Retire only this start.
                if APP_INSTANCE.player is player and getattr(player, "prepared_generation", None) == generation:
                    player.stop()
                return False
            if not deferred_cursor:
                _set_playback_clock_position(position)
                _tidal_ram.active_transport_id = _memory_request.transport_id
            _arm_active_queue_auto_advance()
        if _memory_request and _memory_request.defer_queue_index:
            save_queue(notify=False)
        if _tidal_ram.ram_daily:
            return False
        def _prefetch_targets():
            with _QUEUE_LOCK:
                here = QUEUE_INDEX
                if not 0 <= here < len(PLAY_QUEUE):
                    return backend, ()
                if str(PLAY_QUEUE[here]) != str(track_id):
                    return None
            pending = _tidal_ram.preparation
            if pending and pending.track_id != str(track_id):
                return None
            _tidal_memory_retain_nearby(backend, here)
            return backend, tuple(next_id for _, next_id in _tidal_memory_next_targets())
        _tidal_ram.start_prefetch(GLib.idle_add, _prefetch_targets)
    except tidal_memory.CachedPreparedUnavailable:
        if _tidal_ram.fail_cached_preparation(_memory_request):
            logger.info("Cached prepared selection no longer available: track_id=%s", track_id)
            _publish_tidal_playback_change("preparation")
        return False
    except Exception as e:
        if handoff_attempted:
            _tidal_memory_publish_handoff_fault(_memory_request, player, str(e))
        logger.warning("Queue playback failed: %s", e)


def _tidal_memory_complete_and_notify(callback, uri, request, cancelled, retry, audio=None, session=None):
    current = _tidal_ram.preparation is request
    revision = _TIDAL_CURSOR_PUBLICATION_REVISION
    try:
        return _tidal_ram.complete(callback, uri, request, cancelled, retry, audio=audio, session=session)
    finally:
        if current and revision == _TIDAL_CURSOR_PUBLICATION_REVISION:
            if not (uri and _publish_tidal_track_committed(
                request, CURRENT_CONTEXT, CURRENT_STREAM_INFO, request.resume_position,
            )):
                _publish_tidal_playback_change("preparation")


def _play_natural_queue_index(index, expected_selection):
    return play_queue_index(index, _tidal_skipped_track_ids=frozenset(),
                            _tidal_expected_selection=expected_selection)


def _handle_tidal_queue_issue(request, index, error):
    track_id = request.track_id
    skipped_ids = request.skipped_track_ids
    capacity = isinstance(error, tidal_memory.AudioCapacityError)
    notice = {
        "id": uuid.uuid4().hex,
        "track_id": track_id,
        "title": (PLAY_QUEUE_META_CACHE.get(track_id) or {}).get("title"),
        "skipped": skipped_ids is not None,
    }
    if capacity:
        notice["shortfall_bytes"] = request.shortfall or None
    if not _tidal_ram.note_queue_issue(request, notice, capacity=capacity):
        return False
    reason = "audio capacity exhausted" if capacity else "catalog track unavailable"
    logger.warning("TIDAL %s: track_id=%s automatic=%s", reason, track_id, notice["skipped"])
    if skipped_ids is None:
        _disarm_queue_auto_advance(f"selected TIDAL {reason}")
        _reset_idle_playback_context()
        return False

    skipped_ids = skipped_ids | {track_id}
    with _QUEUE_LOCK:
        size = len(PLAY_QUEUE)
        indices = range(index + 1, size)
        if REPEAT_MODE == "all":
            indices = ((index + offset) % size for offset in range(1, size))
        elif REPEAT_MODE == "one":
            indices = ()
        target = next(
            ((i, str(PLAY_QUEUE[i])) for i in indices if str(PLAY_QUEUE[i]) not in skipped_ids),
            None,
        )
    if target is None:
        return _finalize_end_of_queue_playback("No playable TIDAL track remains in this advance")
    next_index, next_id = target
    next_meta = PLAY_QUEUE_META_CACHE.get(next_id) or {}
    if _queue_item_source(next_id, next_meta) != "tidal":
        return _finalize_end_of_queue_playback("Unsupported saved queue entry")
    _tidal_memory_schedule_next(next_index, next_id, replace_pending=True, replace_request=request,
                               skipped_track_ids=skipped_ids)
    return False


def play_next_track(*, expected_selection=None):
    global QUEUE_INDEX, REPEAT_MODE
    expected = _tidal_ram.selection_state if expected_selection is None else expected_selection

    def finish(reason):
        # Keep selection admission serialized through stop. This GLib callback
        # can run after another request has replaced the last queue item.
        with _tidal_ram.navigation_lock:
            if _tidal_ram.selection_state != expected or _tidal_memory_pending():
                return False
            return _finalize_end_of_queue_playback(reason)

    def advance(index):
        if _tidal_ram.selection_state != expected or _tidal_memory_pending():
            return False
        return _play_natural_queue_index(index, expected)

    if REPEAT_MODE == "one":
        logger.info("Repeat one: replaying track %s", QUEUE_INDEX)
        GLib.idle_add(advance, QUEUE_INDEX)
        return
    next_index = QUEUE_INDEX + 1
    current_id = str(PLAY_QUEUE[QUEUE_INDEX]) if PLAY_QUEUE and 0 <= QUEUE_INDEX < len(PLAY_QUEUE) else ""
    logger.info(
        "play_next_track: current_index=%s queue_length=%s repeat=%s current_id=%s next_index=%s",
        QUEUE_INDEX,
        len(PLAY_QUEUE),
        REPEAT_MODE,
        current_id,
        next_index,
    )
    if REPEAT_MODE == "all" and next_index >= len(PLAY_QUEUE):
        logger.info("Repeat all: wrapping queue to start")
        next_index = 0
    if next_index < len(PLAY_QUEUE):
        logger.info("Playing next track")
        GLib.idle_add(advance, next_index)
    else:
        GLib.idle_add(finish, "End of queue")


def _tidal_memory_pending():
    return _tidal_ram.preparation is not None or _tidal_ram.pending_selection is not None


def _tidal_memory_output_fault(player, track_id, last_failure=None):
    audio = _tidal_ram.active_audio
    generation = _tidal_ram.active_prepared_generation
    if generation is None or not audio or str(audio.selection[0]) != str(track_id):
        return None
    player_generation = getattr(player, "prepared_generation", None)
    if player_generation == generation:
        error = getattr(player, "prepared_output_failure", None)
        if (error and generation == player.prepared_generation == _tidal_ram.active_prepared_generation
                and audio is _tidal_ram.active_audio):
            return error, generation
    if player_generation is None and PAUSED_PIPELINE_RELEASED:
        # Stop retires the loaded PCM but the selected track and its fault still
        # own resume until the user chooses a new position or track.
        if last_failure is None:
            read_failure = getattr(player, "get_last_prepared_output_failure", None)
            last_failure = read_failure() if callable(read_failure) else None
        if (last_failure and last_failure.get("outcome") == "stopped"
                and last_failure.get("generation") == generation
                and str(last_failure.get("track_id")) == str(track_id)
                and getattr(player, "prepared_generation", None) is None
                and generation == _tidal_ram.active_prepared_generation and audio is _tidal_ram.active_audio):
            mode = last_failure.get("requested") or "source-pages"
            return f"{mode}:{last_failure['reason']}", generation
    return None


def _tidal_memory_output_error_payload(fault, track_id, *, position=None):
    error, generation = fault
    return {"result": "error", "source": "tidal", "error": error,
            "prepared_output_error": error, "playing": False, "position": position,
            "current_track_id": track_id, "generation": generation}


def _tidal_memory_save_output_position(reason, *, confirmed_position=None):
    global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID, PAUSED_PIPELINE_RELEASED
    player = APP_INSTANCE.player
    ctx = _status_playback_context(player)
    request = _tidal_ram.preparation
    if ctx.get("source") != "tidal" and not request:
        return False
    track_id = str(ctx.get("current_track_id") or "")
    fault = None
    if track_id and ctx.get("source") == "tidal":
        fault = _tidal_memory_output_fault(player, track_id)
        if fault:
            if PAUSED_PLAYBACK_TRACK_ID == track_id and TIDAL_DEFERRED_SEEK_ID != track_id:
                PAUSED_PLAYBACK_POSITION = 0.0
                PAUSED_PLAYBACK_TRACK_ID = None
        elif PAUSED_PLAYBACK_TRACK_ID != track_id:
            position = confirmed_position
            if position is None:
                position = _player_position_seconds(player)
                if not position and PLAYBACK_START_TIME:
                    position = max(0.0, time.time() - PLAYBACK_START_TIME)
            PAUSED_PLAYBACK_POSITION = _playback_display_position(position, ctx)
            PAUSED_PLAYBACK_TRACK_ID = track_id
    PAUSED_PIPELINE_RELEASED = True
    logger.info("TIDAL output parked: %s track=%s position=%s",
                reason, track_id, "unknown" if fault else f"{PAUSED_PLAYBACK_POSITION:.3f}")
    return True


def _tidal_playback_output_stopped(player, generation):
    active = _tidal_ram.active_audio
    if (getattr(APP_INSTANCE, "player", None) is player
            and generation is not None and generation == _tidal_ram.active_prepared_generation
            and generation == player.prepared_generation and active
            and _tidal_memory_output_fault(player, active.selection[0])):
        if _tidal_ram.ram_daily:
            record_phase("output_ended", active.selection[0])
            _tidal_ram.cancel_lookahead()
        _cancel_tidal_eos_watchdog()
        _dac_availability_watch.invalidate()
        _publish_tidal_playback_change("output-fault")
    return False


def _tidal_memory_output_lost():
    service = getattr(APP_INSTANCE, "session_host", None)
    if service is not None:
        return service.device_lost()
    player = APP_INSTANCE.player
    ctx = _status_playback_context(player)
    active = _tidal_ram.active_audio
    generation = _tidal_ram.active_prepared_generation
    confirmed_position = None
    if (ctx.get("source") == "tidal" and active and generation is not None
            and str(active.selection[0]) == str(ctx.get("current_track_id"))
            and generation == getattr(player, "prepared_generation", None)):
        route = player.get_prepared_output_status()
        if route and route.get("generation") == generation:
            # The monitor can arrive ahead of the native fault. Resolve the
            # outgoing position while its generation still owns the PCM.
            if route.get("actual") == "source-pages":
                confirmed_position = player.pause_source_pages_for_output_loss(route)
            if (APP_INSTANCE.player is not player or player.prepared_generation != generation
                    or _tidal_ram.active_prepared_generation != generation or _tidal_ram.active_audio is not active):
                return
    if not _tidal_memory_save_output_position("selected DAC disconnected", confirmed_position=confirmed_position):
        return
    _invalidate_tidal_stream_resolution("selected DAC disconnected")
    _disarm_queue_auto_advance("selected DAC disconnected")
    _cancel_idle_release()
    player.exclusive_lock_mode = False
    player.bit_perfect_mode = False
    player.active_rate_switch = False
    player.stop()
    _dac_availability_watch.invalidate()
    _publish_tidal_playback_change("output-lost")


def _audio_output_watch_changed(basename, event):
    card, device = _alsa_device_numbers(ALSA_DEVICE)
    if card is None or device is None or event not in (
        "created", "deleted", "attribute-changed", "moved-in", "moved-out",
    ):
        return
    pcm = f"pcmC{card}D{device}p"
    if basename == pcm and event in ("deleted", "moved-out"):
        _tidal_memory_output_lost()
    selected_edge = basename in (pcm, f"controlC{card}")
    alternate_edge = (event != "attribute-changed" and re.fullmatch(rf"pcmC\d+D{device}p", basename)
                      and not (_DAC_SOUND_ROOT / pcm).exists())
    if selected_edge or alternate_edge:
        _refresh_dac_observer(repair=True)


def _tidal_memory_monitor_output():
    from gi.repository import Gio
    global _DAC_OUTPUT_OBSERVER

    def lost(monitor):
        global _DAC_OUTPUT_OBSERVER
        with _DAC_OBSERVER_LOCK:
            if not _DAC_OUTPUT_OBSERVER or _DAC_OUTPUT_OBSERVER[0] is not monitor:
                return
            _DAC_OUTPUT_OBSERVER = None
        _refresh_dac_observer()

    def changed(monitor, file, other, event):
        observer = _DAC_OUTPUT_OBSERVER
        if not observer or observer[0] is not monitor:
            return
        name = file.get_basename()
        nick = event.value_nick
        if (nick in ("pre-unmount", "unmounted")
                or (name == _DAC_SOUND_ROOT.name and nick in ("deleted", "moved-out"))):
            lost(monitor)
        elif name == _DAC_SOUND_ROOT.name and nick in ("created", "moved-in"):
            _refresh_dac_observer(repair=True)
        elif nick == "renamed" and other is not None:
            _audio_output_watch_changed(name, "moved-out")
            _audio_output_watch_changed(other.get_basename(), "moved-in")
        else:
            _audio_output_watch_changed(name, nick)

    def cancelled(monitor, _):
        if monitor.is_cancelled():
            lost(monitor)

    with _DAC_OBSERVER_LOCK:
        try:
            root = _DAC_SOUND_ROOT.stat()
            identity = root.st_dev, root.st_ino
        except OSError:
            identity = None
        old = _DAC_OUTPUT_OBSERVER
        if old and old[1] == identity and not old[0].is_cancelled():
            return old[0]
        try:
            directory = Gio.File.new_for_path(str(_DAC_SOUND_ROOT))
            monitor = directory.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
        except (OSError, GLib.Error):
            monitor = None
        _DAC_OUTPUT_OBSERVER = (monitor, identity) if monitor is not None else None
        if monitor is not None:
            monitor.connect("changed", changed)
            monitor.connect("notify::cancelled", cancelled)
    if old:
        old[0].cancel()
    return monitor


def _tidal_memory_preroll_at(player, position, request):
    # Load the local PCM in PAUSED so the first audible frame follows the seek.
    player.pause()
    deadline = time.monotonic() + 1
    while _tidal_ram.preparation is request:
        raw = player.get_position()
        if isinstance(raw, (tuple, list)) and len(raw) > 1 and raw[1] > 0:
            player.seek(position)
            if not player.output_error:
                return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    return False


def _tidal_memory_playable_position(position, pcm):
    # Leave real samples to drain after a seek all the way to the end.
    return min(position, max(0, pcm.frames / pcm.rate - 0.01))


def _tidal_memory_blocks_seek():
    request = _tidal_ram.preparation
    return request is not None


def _tidal_memory_retain_nearby(backend, index):
    with _QUEUE_LOCK:
        count = len(PLAY_QUEUE)
        track_ids = []
        if 0 <= index < count:
            for offset in (-1, 0, 1, 2):
                pos = index + offset
                if REPEAT_MODE == "all":
                    pos %= count
                if 0 <= pos < count:
                    track_id = str(PLAY_QUEUE[pos])
                    if _queue_item_source(track_id, PLAY_QUEUE_META_CACHE.get(track_id, {}) or {}) == "tidal":
                        track_ids.append(track_id)
    _tidal_ram.set_window(backend, track_ids)


def _tidal_memory_next_targets_locked(here):
    count = len(PLAY_QUEUE)
    if REPEAT_MODE == "one" or not 0 <= here < count:
        return []
    result = []
    for offset in range(1, min(3, count)):
        index = here + offset
        if index >= count:
            if REPEAT_MODE != "all":
                break
            index %= count
        track_id = str(PLAY_QUEUE[index])
        meta = PLAY_QUEUE_META_CACHE.get(track_id, {}) or {}
        if _queue_item_source(track_id, meta) != "tidal":
            break
        if meta.get("playable") is not False:
            result.append((index, track_id))
    return result


def _tidal_memory_next_targets(from_index=None):
    with _QUEUE_LOCK:
        return _tidal_memory_next_targets_locked(QUEUE_INDEX if from_index is None else from_index)


def _tidal_memory_reorder_window_locked(index):
    count = len(PLAY_QUEUE)
    if not 0 <= index < count:
        return ()
    preceding = index - 1 if index or REPEAT_MODE != "all" else count - 1
    tracks = []
    for position in (preceding, index):
        if position >= 0:
            track_id = str(PLAY_QUEUE[position])
            meta = PLAY_QUEUE_META_CACHE.get(track_id, {}) or {}
            if _queue_item_source(track_id, meta) == "tidal":
                tracks.append(track_id)
    return tuple(tracks) + tuple(track_id for _, track_id in _tidal_memory_next_targets_locked(index))


def _tidal_memory_target_index_locked(request):
    if 0 <= request.index < len(PLAY_QUEUE) and str(PLAY_QUEUE[request.index]) == request.track_id:
        return request.index
    return -1


def _tidal_memory_target_index(request):
    with _QUEUE_LOCK:
        return _tidal_memory_target_index_locked(request)


def _tidal_memory_publish_queue_cursor(
    request, *, context=None, stream_info=None, position=None, failed=False, output_failure=None,
):
    def publish():
        global QUEUE_INDEX
        global _TIDAL_CURSOR_PUBLICATION_REVISION
        global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID, TIDAL_DEFERRED_SEEK_ID, PAUSED_PIPELINE_RELEASED
        index = _tidal_memory_target_index_locked(request)
        if index < 0:
            return False
        if context is not None:
            CURRENT_CONTEXT.update(context)
            CURRENT_STREAM_INFO.update(stream_info)
            _set_playback_clock_position(position)
            _tidal_ram.active_transport_id = request.transport_id
            _tidal_ram.record_parked_selection_commit_locked(request, index)
            PAUSED_PLAYBACK_POSITION = 0.0
            PAUSED_PLAYBACK_TRACK_ID = None
            TIDAL_DEFERRED_SEEK_ID = None
            PAUSED_PIPELINE_RELEASED = False
        if output_failure is None:
            QUEUE_INDEX = index
        else:
            output_failure["committed_track_id"] = str(PLAY_QUEUE[QUEUE_INDEX]) if 0 <= QUEUE_INDEX < len(PLAY_QUEUE) else ""
            output_failure["index"] = index
            if output_failure.get("rejection"):
                player = APP_INSTANCE.player
                output_failure["incident"] = player.remember_prepared_output_rejection(
                    request.track_id, (PLAY_QUEUE_META_CACHE.get(request.track_id) or {}).get("title"),
                    output_failure["rejection"],
                )
        _TIDAL_CURSOR_PUBLICATION_REVISION += 1
        return True

    with _TIDAL_CURSOR_PUBLICATION_LOCK:
        committed = _tidal_ram.publish_preparation(
            request, _QUEUE_LOCK, publish, failed=failed, output_failure=output_failure,
        )
    if committed:
        if output_failure is not None:
            _disarm_queue_auto_advance("TIDAL output fault")
        if context is not None and _publish_tidal_track_committed(request, context, stream_info, position):
            return committed
        _publish_tidal_playback_change("output-fault" if output_failure else "preparation")
    return committed


def _tidal_memory_publish_handoff_fault(request, player, error):
    failure = {"track_id": request.track_id, "generation": getattr(player, "prepared_generation", None),
               "reason": error}
    read_rejection = getattr(player, "get_prepared_output_rejection", None)
    route = read_rejection() if callable(read_rejection) else None
    if isinstance(route, dict) and error == f"{route['requested']}:{route['rejection']['reason']}":
        failure.update(rejection=route, generation=route["generation"],
                       resume_position=request.resume_position, transport_id=request.transport_id)
    return _tidal_memory_publish_queue_cursor(request, output_failure=failure)


def _tidal_memory_queue_sample_locked():
    committed = str(PLAY_QUEUE[QUEUE_INDEX]) if 0 <= QUEUE_INDEX < len(PLAY_QUEUE) else ""
    failure = _tidal_ram.failed_handoff
    if failure and failure["committed_track_id"] != committed:
        failure = None
    return _tidal_ram.preparation, QUEUE_INDEX, len(PLAY_QUEUE), failure


def _tidal_memory_current_handoff_fault(source):
    if source not in (None, "tidal") or not _tidal_ram.failed_handoff:
        return None
    with _QUEUE_LOCK:
        return _tidal_memory_queue_sample_locked()[3]


def _tidal_memory_reject_loaded_resume(player, index, track_id, position, generation):
    global _TIDAL_CURSOR_PUBLICATION_REVISION
    read_rejection = getattr(player, "get_prepared_output_rejection", None)
    route = read_rejection() if callable(read_rejection) else None
    if not isinstance(route, dict) or route.get("generation") != generation:
        return None
    with _TIDAL_CURSOR_PUBLICATION_LOCK, _tidal_ram.state_lock, _QUEUE_LOCK:
        if (_tidal_ram.preparation is not None or _tidal_ram.active_prepared_generation != generation
                or generation != player.prepared_generation or index != QUEUE_INDEX
                or not 0 <= index < len(PLAY_QUEUE) or str(PLAY_QUEUE[index]) != str(track_id)):
            return {"result": "superseded"}
        track_id = str(track_id)
        reason = f"{route['requested']}:{route['rejection']['reason']}"
        incident = player.remember_prepared_output_rejection(
            track_id, (PLAY_QUEUE_META_CACHE.get(track_id) or {}).get("title"), route,
        )
        _tidal_ram.failed_handoff = {
            "track_id": track_id, "committed_track_id": track_id, "index": index,
            "generation": generation, "reason": reason, "rejection": route, "incident": incident,
            "resume_position": position, "transport_id": _tidal_ram.active_transport_id or f"loaded-{generation}",
        }
        _TIDAL_CURSOR_PUBLICATION_REVISION += 1
    _disarm_queue_auto_advance("TIDAL output fault")
    _publish_tidal_playback_change("output-fault")
    return _tidal_memory_output_error_payload((reason, generation), track_id, position=position)


def _tidal_memory_retry_rejected_output(failure):
    index, track_id = failure["index"], failure["track_id"]
    with _QUEUE_LOCK:
        if not 0 <= index < len(PLAY_QUEUE) or str(PLAY_QUEUE[index]) != track_id:
            return {"result": "superseded"}
    try:
        _require_audio_output_for_playback("retry TIDAL output")
    except AudioOutputUnavailable as error:
        return error.to_payload()
    request = _tidal_ram.begin_preparation(
        index, track_id, defer_queue_index=True, only_if_idle=True, replace_failure=failure,
    )
    if request is None:
        return {"result": "superseded"}
    request.resume_position = failure["resume_position"]
    return _tidal_memory_schedule_play(request)


def _tidal_memory_status_sample(player):
    # Take the cursor and preparation together, then release both locks before
    # asking the player for live data. A pending sample already owns its target.
    for _ in range(3):
        with _TIDAL_CURSOR_PUBLICATION_LOCK, _QUEUE_LOCK:
            revision = _TIDAL_CURSOR_PUBLICATION_REVISION
            queue_sample = _tidal_memory_queue_sample_locked()
            stream_info = CURRENT_STREAM_INFO.copy()
            started_at = PLAYBACK_START_TIME
            pending_context = CURRENT_CONTEXT.copy() if queue_sample[0] else None
        if queue_sample[0]:
            context = {"source": "tidal", "context": pending_context}
            return context, 0, False, 0, started_at, stream_info, queue_sample
        context = _status_playback_context(player)
        context["context"] = dict(context.get("context") or {})
        raw_position = int(_player_position_seconds(player))
        playing = bool(player.is_playing())
        paused_position = _resume_position_for_track(context.get("current_track_id"))
        with _TIDAL_CURSOR_PUBLICATION_LOCK:
            if revision == _TIDAL_CURSOR_PUBLICATION_REVISION:
                return context, raw_position, playing, paused_position, started_at, stream_info, queue_sample
    # A burst of completed handoffs can outpace a slow read. Return a cursor
    # without playback metadata and let the next poll sample the live route.
    with _TIDAL_CURSOR_PUBLICATION_LOCK, _QUEUE_LOCK:
        queue_sample = _tidal_memory_queue_sample_locked()
        return {"playback_state": "idle"}, 0, False, 0, None, CURRENT_STREAM_INFO.copy(), queue_sample



def _tidal_playback_target(track_id, request=None):
    epoch = _playback_status_events.sample().epoch
    if request is not None:
        return f"{epoch}:{request.transport_id}" if request.track_id == str(track_id) else None
    failure = _tidal_memory_current_handoff_fault(None)
    if failure and failure.get("transport_id"):
        return f"{epoch}:{failure['transport_id']}" if failure["track_id"] == str(track_id) else None
    audio = _tidal_ram.active_audio
    generation = _tidal_ram.active_prepared_generation
    if audio is None or generation is None or str(audio.selection[0]) != str(track_id):
        return None
    token = getattr(_tidal_ram, "active_transport_id", None) or f"loaded-{generation}"
    return f"{epoch}:{token}"


def _current_playback_target():
    request = _tidal_ram.preparation
    if request is not None:
        return _tidal_playback_target(request.track_id, request)
    player = getattr(APP_INSTANCE, "player", None)
    context = _status_playback_context(player)
    failure = _tidal_memory_current_handoff_fault(context.get("source"))
    if failure and failure.get("rejection"):
        return _tidal_playback_target(failure["track_id"])
    if context.get("source") != "tidal" or not context.get("current_track_valid"):
        return None
    return _tidal_playback_target(context.get("current_track_id"))


def _playback_target_changed():
    return {"ok": False, "error": "playback_target_changed"}


def _tidal_preparing_snapshot(request):
    with _QUEUE_LOCK:
        meta = dict(PLAY_QUEUE_META_CACHE.get(request.track_id) or {})
        index, length = QUEUE_INDEX, len(PLAY_QUEUE)
    return {
        **{field: meta.get(field) for field in ("title", "artist", "album", "cover", "duration")},
        "source": "tidal", "current_track_valid": True, "playing": False, "position": request.resume_position,
        "current_track_id": request.track_id, "queue_index": index, "queue_length": length,
        "playback_target": _tidal_playback_target(request.track_id, request), "playback_state": "preparing",
        "tidal_memory_pending": True, "tidal_memory_autoplay": request.autoplay,
        "tidal_memory_preserve_on_offline": True,
        "tidal_memory_target": {"track_id": request.track_id, "title": meta.get("title")},
        "prepared_output": None, "prepared_output_geometry": None, "prepared_output_error": None,
    }


def _publish_tidal_preparing(request):
    playback = _tidal_preparing_snapshot(request) if _playback_status_events.has_subscribers() else None
    # STOP does not need navigation. Order this event against cancellation,
    # without holding the state lock while taking the snapshot or dispatching.
    with _tidal_ram.state_lock:
        if _tidal_ram.preparation is not request:
            return False
        if playback is not None:
            playback["tidal_memory_autoplay"] = request.autoplay
            return _publish_tidal_playback_change("preparing", playback=playback)
        return _publish_tidal_playback_change("preparing")


def _tidal_memory_source_quality(player, track_id, generation):
    audio = _tidal_ram.active_audio
    pcm = audio.pcm if audio and str(audio.selection[0]) == str(track_id) else None
    if (pcm is None or pcm.source_codec not in ("FLAC", "AAC", "ALAC")
            or generation is None or generation != getattr(player, "prepared_generation", None)
            or generation != _tidal_ram.active_prepared_generation
            or audio is not _tidal_ram.active_audio or _tidal_ram.preparation is not None):
        return None
    return {"codec": pcm.source_codec, "sample_rate": pcm.source_rate,
            "bit_depth": pcm.source_bit_depth if pcm.source_codec == "FLAC" else None}


def _publish_tidal_track_committed(request, context, stream_info, position):
    if not _playback_status_events.has_subscribers():
        return False
    player = getattr(APP_INSTANCE, "player", None)
    get_route = getattr(player, "get_prepared_output_status", None)
    route = get_route() if callable(get_route) else None
    if not route or route.get("actual") != "source-pages" or not player.is_playing():
        return False
    target = _tidal_playback_target(request.track_id, request)
    with _QUEUE_LOCK:
        index, length = QUEUE_INDEX, len(PLAY_QUEUE)
    if _current_playback_target() != target or route.get("generation") != _tidal_ram.active_prepared_generation:
        return False
    audio_state = _audio_output_state()
    playback = {
        **{field: context.get(field) for field in (
            "title", "artist", "artist_id", "artists", "album", "album_id", "cover",
            "duration", "context_type", "context_id", "context_title",
        )},
        **{field: stream_info.get(field) for field in ("sample_rate", "bit_depth", "codec")},
        "tidal_source_quality": _tidal_memory_source_quality(player, request.track_id, route["generation"]),
        **audio_state, **_bit_perfect_state(audio_state),
        "source": "tidal", "current_track_valid": True, "playing": True, "position": position,
        "current_track_id": request.track_id, "queue_index": index, "queue_length": length,
        "playback_target": target, "playback_state": "playing", "prepared_output": route,
        "prepared_output_geometry": _prepared_output_geometry(player, route["generation"]),
        "tidal_memory_pending": False, "tidal_memory_target": None, "tidal_memory_waiting_network": False,
        "tidal_memory_preserve_on_offline": True, "tidal_memory_unavailable": _tidal_ram.unavailable_notice,
        "tidal_memory_capacity": _tidal_ram.capacity_notice, "logged_in": _tidal_login_snapshot(),
        "prepared_output_error": None, "tidal_prepared_sample_rate": getattr(player, "prepared_output_rate", None),
        "repeat": REPEAT_MODE, "shuffle": SHUFFLE_ON,
    }
    _publish_tidal_playback_change("track-committed", playback=playback)
    return True


def _tidal_memory_schedule_play(request):
    if _publish_tidal_preparing(request) is False:
        return {"result": "ok", "track": request.track_id, "playing": False}
    GLib.idle_add(lambda: play_queue_index(request.index, _resume_position=request.resume_position,
                                          _memory_request=request))
    return {"result": "preparing", "source": "tidal", "playing": False, "track": request.track_id,
            "position": request.resume_position, "tidal_memory_preparing": True,
            "tidal_memory_autoplay": request.autoplay}


def _tidal_cached_prepared_selection(track_id, meta):
    if not track_id or _queue_item_source(track_id, meta) != "tidal" or APP_INSTANCE is None:
        return None
    backend, player = APP_INSTANCE.backend, APP_INSTANCE.player
    cached = _tidal_ram.select_cached_prepared(backend, track_id)
    if cached is None or _tidal_memory_output_fault(player, track_id):
        return None
    supports_mode = getattr(player, "supports_prepared_output_mode", None)
    supports_format = getattr(player, "can_load_prepared_pcm_format", None)
    if callable(supports_mode) and supports_mode() and callable(supports_format) and supports_format(cached.audio.pcm.sample_format):
        return cached
    return None


def _tidal_memory_resume_same_parked_item(track_id, index=None):
    request = _tidal_ram.preparation
    if request is None or request.track_id != track_id or not request.parked_prepared:
        return None
    backend, player = APP_INSTANCE.backend, APP_INSTANCE.player
    if _tidal_memory_output_fault(player, track_id):
        return None

    def matches_item():
        with _QUEUE_LOCK:
            return (index in (None, request.index) and 0 <= request.index < len(PLAY_QUEUE)
                    and PLAY_QUEUE[request.index] == track_id and PLAY_QUEUE.count(track_id) == 1
                    and _queue_item_source(track_id, PLAY_QUEUE_META_CACHE.get(track_id)) == "tidal")

    if index is None:
        if request.parked is not None:
            if not matches_item() or not _tidal_ram.prepared_request_current(backend, request):
                return None
            try:
                _require_audio_output_for_playback("TIDAL playback")
            except AudioOutputUnavailable as error:
                return error.to_payload()
    if not _tidal_ram.resume_parked_selection(backend, request, matches_item, GLib.idle_add):
        return None
    _publish_tidal_playback_change("resume")
    return {"result": "preparing", "source": "tidal", "track": request.track_id, "playing": False,
            "position": request.resume_position, "tidal_memory_preparing": True, "tidal_memory_autoplay": request.autoplay}


def _tidal_memory_recent_parked_target(track_id, arrived_at, index=None):
    if _tidal_ram.parked_selection_commit is None or APP_INSTANCE is None:
        return None
    backend, player = APP_INSTANCE.backend, APP_INSTANCE.player

    def matches_playing_item(committed_index, generation):
        if (player.prepared_generation != generation or not player.is_playing()
                or _tidal_memory_output_fault(player, track_id)):
            return False
        with _QUEUE_LOCK:
            return (QUEUE_INDEX == committed_index and 0 <= committed_index < len(PLAY_QUEUE)
                    and PLAY_QUEUE[committed_index] == track_id and PLAY_QUEUE.count(track_id) == 1
                    and _queue_item_source(track_id, PLAY_QUEUE_META_CACHE.get(track_id)) == "tidal")

    transport = _tidal_ram.recent_parked_selection_transport(backend, track_id, index, matches_playing_item, arrived_at)
    if transport is not None:
        return f"{_playback_status_events.sample().epoch}:{transport}"
    return None


def _direct_tidal_selection(track_id, arrived_at):
    """Admit the legacy selection without holding navigation across output or WAN checks."""
    global QUEUE_INDEX, _QUEUE_REORDER_REVISION
    if _queue_item_source(track_id, None) != "tidal":
        return {"ok": False, "error": "unsupported_source"}
    observed = _tidal_ram.selection_generation
    parked = _tidal_memory_resume_same_parked_item(track_id)
    if parked is not None:
        return parked
    parked_target = _tidal_memory_recent_parked_target(track_id, arrived_at)
    if parked_target is not None:
        return {"result": "playing", "track": track_id, "playing": True,
                "deduplicated": True, "playback_target": parked_target}

    # Do not revoke a native start between Play and publication of its cursor.
    with _tidal_ram.navigation_lock, _tidal_ram.state_lock:
        if observed != _tidal_ram.selection_generation:
            return {"result": "superseded"}
        ticket = _tidal_ram.reserve_selection_locked()
        expected = _tidal_ram.selection_state
    try:
        with _QUEUE_LOCK:
            queue_meta = PLAY_QUEUE_META_CACHE.get(track_id) or {}
        cached = _tidal_cached_prepared_selection(track_id, queue_meta)
        if cached is None and not _online_state_payload(force=True).get("online"):
            return _offline_online_source_payload()
        try:
            _require_audio_output_for_playback("Tidal playback")
        except AudioOutputUnavailable as error:
            return error.to_payload()

        with _tidal_ram.navigation_lock:
            with _tidal_ram.state_lock, _QUEUE_LOCK:
                if _tidal_ram.pending_selection != ticket or _tidal_ram.selection_state != expected:
                    return {"result": "superseded"}
                _queue_ensure_canonical_locked()
                if track_id in PLAY_QUEUE:
                    index = PLAY_QUEUE.index(track_id)
                else:
                    PLAY_QUEUE[:] = ORIGINAL_QUEUE[:] = [track_id]
                    QUEUE_INDEX = index = 0
                    _QUEUE_REORDER_REVISION += 1
            _invalidate_tidal_stream_resolution("direct-tidal-selection", preserve_preparation=True)
            request = _tidal_ram.begin_preparation(
                index, track_id, defer_queue_index=True, cached_prepared=cached, expected_selection=expected,
            )
            # The queue edit already committed. A later STOP cancels only the start.
            if request is None:
                return {"result": "ok", "track": track_id, "playing": False}
            return _tidal_memory_schedule_play(request)
    finally:
        with _tidal_ram.state_lock:
            if _tidal_ram.pending_selection == ticket:
                _tidal_ram.pending_selection = None


def _valid_next_replacement(body):
    """Only accept a queue description. Playback URLs and credentials stay on the host."""
    fields = {"tracks", "start_index", "context_type", "context_id", "context_title", "prepared_only"}
    if not isinstance(body, dict) or body.keys() - fields:
        return False
    tracks, index = body.get("tracks"), body.get("start_index")
    if (not isinstance(tracks, list) or not 0 < len(tracks) <= 65536
            or type(index) is not int or not 0 <= index < len(tracks)
            or type(body.get("prepared_only", False)) is not bool
            or (body.get("prepared_only") and len(tracks) != 1)):
        return False
    if (body.get("context_type") not in ("track", "album", "artist", "mix", "playlist",
                                        "tidal_radio_track", "tidal_radio_artist")
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", str(body.get("context_id") or ""))
            or not isinstance(body.get("context_title", ""), str)):
        return False
    availability = {}
    for i, row in enumerate(tracks):
        if (not isinstance(row, dict)
                or row.keys() - {"id", "source", "title", "artist", "duration", "quality", "cover", "playable"}
                or row.get("source") != "tidal"
                or not re.fullmatch(r"[1-9][0-9]{0,18}", str(row.get("id")))
                or any(not isinstance(row.get(k, ""), str) for k in ("title", "artist", "quality", "cover"))):
            return False
        allowed = row.get("playable", True)
        if (type(allowed) is not bool or (i == index and not allowed)
                or availability.setdefault(str(row["id"]), allowed) != allowed):
            return False
        duration = row.get("duration", 0)
        if type(duration) not in (int, float) or not 0 <= duration <= 2**31:
            return False
        cover = row.get("cover")
        if cover and not re.fullmatch(r"https://resources\.tidal\.com/images/[\w/-]+\.(?:jpe?g|png|webp)", cover):
            return False
    return True


def _next_queue_guard_locked(snapshot):
    # An old current item may outlive its original queue.
    if ":" in str(CURRENT_CONTEXT.get("track_id") or ""):
        return {"ok": False, "error": "unsupported_source"}, 422
    if snapshot != f"{QUEUE_INDEX}:{_queue_order_version_locked()}":
        return {"ok": False, "queue_changed": True, "error": "queue_changed"}, 409
    if (0 <= QUEUE_INDEX < len(PLAY_QUEUE) and not _TIDAL_NATIVE_TRACK_ID.fullmatch(
            str(PLAY_QUEUE[QUEUE_INDEX]))):
        return {"ok": False, "error": "unsupported_source"}, 422
    return None


def _next_replace(body, snapshot):
    """Admit one explicit TIDAL selection against the rendered queue version."""
    global QUEUE_INDEX, _QUEUE_REORDER_REVISION
    if not _valid_next_replacement(body):
        return {"ok": False, "error": "invalid_selection"}, 400
    tracks = body["tracks"]
    selected = tracks[body["start_index"]]
    track_id = str(selected["id"])
    with _tidal_ram.state_lock, _QUEUE_LOCK:
        fault = _next_queue_guard_locked(snapshot)
        observed = _tidal_ram.selection_state
    if fault:
        return fault
    app = APP_INSTANCE
    backend = getattr(app, "backend", None)
    session = getattr(backend, "session", None)
    scope = tidal_memory.ResolutionScope.capture(backend) if session is not None else None
    cached = _tidal_cached_prepared_selection(track_id, selected) if scope else None
    if cached is None and (body.get("prepared_only") or not _online_state_payload(force=True).get("online")):
        return _offline_online_source_payload(), 503
    if not scope or not scope.account or not _tidal_login_snapshot():
        return {"ok": False, "error": "tidal_login_required"}, 401
    try:
        _require_audio_output_for_playback("queue replace playback")
    except AudioOutputUnavailable as error:
        return error.to_payload(), 503

    def same_login():
        return (APP_INSTANCE is app and app.backend is backend and backend.session is session
                and _tidal_login_snapshot() and scope.accepts_refresh(tidal_memory.ResolutionScope.capture(backend)))

    selection = track_id, scope.quality
    unavailable = {"ok": False, "error": "unavailable"}, 422
    if cached is None and not scope.shareable():
        return unavailable
    stale = {"ok": False, "queue_changed": True, "error": "queue_changed"}, 409
    with _tidal_ram.navigation_lock:
        with _tidal_ram.state_lock, _QUEUE_LOCK:
            fault = _next_queue_guard_locked(snapshot)
            if fault:
                return fault
            if observed != _tidal_ram.selection_state:
                return stale
            if not same_login() or (cached is not None and not _tidal_ram.replacement_current_locked(
                    backend, selection, cached, None)):
                return unavailable
            ticket = _tidal_ram.reserve_selection_locked()
            generation = _tidal_ram.active_prepared_generation

    def current():
        return (_tidal_ram.pending_selection == ticket and _tidal_ram.active_prepared_generation == generation
                and same_login())

    try:
        source = failure = None
        if cached is None:
            try:
                source = _tidal_ram.replacement_source(backend, selection, current)
            except Exception as error:
                failure = unavailable
                if tidal_memory.is_network_interruption(error):
                    failure = _offline_online_source_payload(), 503

        with _tidal_ram.navigation_lock:
            with _tidal_ram.state_lock, _QUEUE_LOCK:
                if _tidal_ram.pending_selection != ticket:
                    return stale
                if _tidal_ram.active_prepared_generation != generation:
                    return stale
                fault = _next_queue_guard_locked(snapshot)
                if fault:
                    return fault
                if not same_login():
                    return unavailable
                if failure:
                    return failure
                if not _tidal_ram.replacement_current_locked(backend, selection, cached, source):
                    return unavailable
                PLAY_QUEUE[:] = [str(row["id"]) for row in tracks]
                ORIGINAL_QUEUE[:] = PLAY_QUEUE
                PLAY_QUEUE_META_CACHE.clear()
                PLAY_QUEUE_META_CACHE.update((str(row["id"]), row) for row in tracks)
                QUEUE_INDEX = body["start_index"]
                if SHUFFLE_ON:
                    _queue_shuffle_future_after_current_locked(_queue_current_identity_locked())
                CURRENT_CONTEXT.update(context_type=body["context_type"], context_id=str(body["context_id"]),
                                       context_title=body.get("context_title") or None)
                _QUEUE_REORDER_REVISION += 1
                index, length = QUEUE_INDEX, len(PLAY_QUEUE)
            # Keep natural continuation blocked through the handoff. A stop can
            # invalidate this ticket even while navigation is serialized.
            _invalidate_tidal_stream_resolution("queue-replace", preserve_preparation=True)
            save_queue()
            request = _tidal_ram.begin_preparation(index, track_id, defer_queue_index=True,
                                                   cached_prepared=cached, replacement=source,
                                                   expected_selection=(ticket, generation))
            # The queue and context committed together above. A subsequent
            # STOP cancels preparation without retracting that accepted edit.
            if request is not None:
                _tidal_memory_schedule_play(request)
    finally:
        with _tidal_ram.state_lock:
            if _tidal_ram.pending_selection == ticket:
                _tidal_ram.pending_selection = None
    return {"result": "ok", "queue_length": length}, 200


def _queue_jump_payload(index, arrived_at, snapshot, *, next_remote=False):
    # Reorder may remap a request as soon as it is admitted, but may not
    # change the occurrence in between validating the row and admitting it.
    with _tidal_ram.navigation_lock:
        with _QUEUE_LOCK:
            if next_remote:
                fault = _next_queue_guard_locked(snapshot)
                if fault:
                    return fault
                if not 0 <= index < len(PLAY_QUEUE):
                    return {"ok": False, "error": "invalid_index"}, 400
                selected = str(PLAY_QUEUE[index])
                row = PLAY_QUEUE_META_CACHE.get(selected) or {}
                if (not _TIDAL_NATIVE_TRACK_ID.fullmatch(selected) or row.get("source", "tidal") != "tidal"
                        or row.get("playable") is False):
                    return {"ok": False, "error": "unavailable"}, 400
            if not _queue_row_snapshot_matches_locked(snapshot):
                return {"ok": False, "queue_changed": True, "error": "Queue changed. Select the track again."}, 409
            if not 0 <= index < len(PLAY_QUEUE):
                return {"error": "index out of range"}, 200
            track_id = str(PLAY_QUEUE[index])
            queue_meta = PLAY_QUEUE_META_CACHE.get(track_id) or {}
            if _queue_item_source(track_id, queue_meta) != "tidal":
                return {"ok": False, "error": "unsupported_source"}, 422
            tidal_target = index, track_id
        if _tidal_memory_resume_same_parked_item(track_id, index) is not None:
            return {"result": "ok"}, 200
        parked_target = _tidal_memory_recent_parked_target(track_id, arrived_at, index)
        if parked_target is not None:
            return {"result": "ok", "deduplicated": True, "playback_target": parked_target}, 200
        replacement = _invalidate_tidal_stream_resolution("queue-jump", replacement_target=tidal_target)
        if replacement:
            _tidal_memory_schedule_play(replacement)
        else:
            save_queue()
            GLib.idle_add(lambda: play_queue_index(index))
        return {"result": "ok"}, 200


def _tidal_memory_navigate(step, expected_target=None):
    with _tidal_ram.navigation_lock:
        return _tidal_memory_navigate_locked(step, expected_target)


def _tidal_memory_navigate_locked(step, expected_target=None):
    global QUEUE_INDEX
    player = APP_INSTANCE.player
    source = _status_playback_context(player).get("source")
    failure = _tidal_memory_current_handoff_fault(source)
    rejected = failure if failure and failure.get("rejection") else None
    if not _tidal_ram.preparation and not rejected and source != "tidal":
        return None
    try:
        _require_audio_output_for_playback("queue navigation")
    except AudioOutputUnavailable as error:
        return error.to_payload()
    if expected_target is not None and _current_playback_target() != expected_target:
        return _playback_target_changed()
    with _QUEUE_LOCK:
        pending = _tidal_ram.preparation
        here = QUEUE_INDEX
        if pending:
            here = _tidal_memory_target_index_locked(pending)
        elif rejected:
            here = rejected["index"]
            if not 0 <= here < len(PLAY_QUEUE) or str(PLAY_QUEUE[here]) != rejected["track_id"]:
                return {"result": "superseded"}
        if not 0 <= here < len(PLAY_QUEUE):
            return None
        index = max(0, here - 1) if step < 0 else here + 1
        if step > 0 and REPEAT_MODE == "one":
            index = here
        if index == len(PLAY_QUEUE) and REPEAT_MODE == "all":
            index = 0
        track_id = str(PLAY_QUEUE[index]) if index < len(PLAY_QUEUE) else None
        if pending and index == here and track_id == pending.track_id:
            # A queue boundary (or repeat-one) selected the same preparation.
            return {"result": "next" if step > 0 else "prev", "tidal_memory_waiting": True, "index": index}
        meta = PLAY_QUEUE_META_CACHE.get(track_id, {}) or {}
        if track_id is not None and _queue_item_source(track_id, meta) != "tidal":
            return {"ok": False, "error": "unsupported_source"}
        if rejected and track_id is None:
            return {"result": "next" if step > 0 else "prev", "index": here}
        if track_id is None:
            if pending:
                QUEUE_INDEX = here
            return None
    request = _tidal_memory_schedule_next(
        index, track_id, previous=pending,
        replace_pending=expected_target is None or pending is not None,
        replace_request=pending if expected_target is not None else None,
        replace_failure=rejected,
    )
    result = {"result": "next" if step > 0 else "prev", "tidal_memory_waiting": True, "index": index}
    if expected_target is not None:
        if request is None:
            return _playback_target_changed()
        result["accepted_target"] = _tidal_playback_target(track_id, request)
    return result


def _tidal_memory_schedule_next(index, track_id, previous=None, replace_pending=False, *,
                                replace_request=None, replace_failure=None, skipped_track_ids=None):
    request = _tidal_ram.begin_preparation(
        index, track_id, defer_queue_index=True, only_if_idle=not replace_pending,
        replace_request=replace_request, replace_failure=replace_failure, skipped_track_ids=skipped_track_ids,
    )
    if request:
        _cancel_tidal_eos_watchdog()
        _MAINTENANCE_PAUSE.clear()
        if previous:
            request.autoplay = previous.autoplay
        if _publish_tidal_preparing(request) is False:
            return None
        def start():
            with _tidal_ram.navigation_lock:
                if _tidal_ram.preparation is not request:
                    return False
                index = _tidal_memory_target_index(request)
                if index < 0:
                    # This idle callback can precede save_queue's reconciliation.
                    return _tidal_memory_reconcile_removed_locked(request)
                player = APP_INSTANCE.player
                if player.is_playing():
                    player.pause()
            play_queue_index(index, _memory_request=request)
            return False
        GLib.idle_add(start)
    return request


def _tidal_memory_reconcile_next():
    request = _tidal_ram.preparation
    if not request:
        return False
    index = _tidal_memory_target_index(request)
    if index >= 0:
        _tidal_memory_retain_nearby(APP_INSTANCE.backend, index)
        return False
    with _tidal_ram.navigation_lock:
        return _tidal_memory_reconcile_removed_locked(request)


def _tidal_memory_reconcile_removed_locked(request):
    if _tidal_ram.preparation is not request:
        return False
    targets = _tidal_memory_next_targets() if request.defer_queue_index else []
    # Keep the old owner until the replacement can claim it atomically.
    # STOP can revoke it even while we hold the navigation lock.
    _invalidate_tidal_stream_resolution("queued TIDAL target removed", preserve_preparation=bool(targets))
    if targets:
        _tidal_memory_schedule_next(
            *targets[0], replace_pending=True, replace_request=request, skipped_track_ids=request.skipped_track_ids,
        )
    return False


def _tidal_memory_set_intent(autoplay):
    request = _tidal_ram.set_preparation_intent(autoplay, GLib.idle_add)
    if not request:
        return None
    return {"result": "preparing" if autoplay else "paused", "playing": False,
            "tidal_memory_preparing": True,
            "tidal_memory_autoplay": autoplay, "position": request.resume_position}


def _tidal_memory_update_status(path, data, queue_sample=None):
    request = _tidal_ram.preparation if queue_sample is None else queue_sample[0]
    track_id = data.get("current_track_id") or data.get("track_id")
    source_generation = _tidal_ram.active_prepared_generation
    data["tidal_memory_preserve_on_offline"] = _tidal_ram.protects_playback_from_offline_probe(track_id)
    data["tidal_memory_error"] = _tidal_ram.failed_track
    capacity = bool(_tidal_ram.failed_track and _tidal_ram.capacity_failed)
    data["tidal_memory_capacity_error"] = capacity
    data["tidal_memory_unavailable"] = _tidal_ram.unavailable_notice
    data["tidal_memory_capacity"] = _tidal_ram.capacity_notice
    notice = _tidal_ram.capacity_notice if capacity else _tidal_ram.unavailable_notice
    if not request and notice and not notice["skipped"] and notice["track_id"] == _tidal_ram.failed_track:
        failed_id = notice["track_id"]
        meta = PLAY_QUEUE_META_CACHE.get(failed_id) or {}
        data.update(playing=False, position=0, playback_state="unavailable", source="tidal",
                    current_track_valid=True, tidal_memory_error_reason="audio_capacity" if capacity else "track_unavailable")
        data["current_track_id" if path == "/status" else "track_id"] = failed_id
        for field in ("title", "artist", "artist_id", "album", "album_id", "cover", "duration"):
            data[field] = meta.get(field)
    player = getattr(globals().get("APP_INSTANCE"), "player", None)
    recent_failure = getattr(player, "get_last_prepared_output_failure", None)
    data["last_prepared_output_failure"] = recent_failure() if callable(recent_failure) else None
    data["prepared_output"] = None
    if path == "/status":
        data["tidal_memory_transfer"] = _tidal_ram.progress()
    if not request and data.get("source") == "tidal":
        rate = getattr(player, "prepared_output_rate", 0)
        if rate:
            data["tidal_prepared_sample_rate"] = rate
            data["output_sample_rate"] = rate
            data["output_bit_depth"] = 32
            active = _tidal_ram.active_audio
            pcm = active.pcm if active and str(active.selection[0]) == str(track_id) else None
            source_rate = data.get("sample_rate")
            bits_lost = None
            if pcm and pcm.rate == rate:
                source_rate = pcm.source_rate
                bits_lost = pcm.bits_lost
                data["tidal_prepared_sample_format"] = pcm.sample_format
                data["tidal_prepared_source_bit_depth"] = pcm.source_bit_depth
                data["tidal_prepared_effective_bit_depth"] = pcm.effective_bit_depth
                data["tidal_prepared_bits_lost"] = bits_lost
                if str(data.get("current_track_id") or data.get("track_id")) == str(track_id):
                    generation = _tidal_ram.active_prepared_generation
                    read_route = getattr(player, "get_prepared_output_status", None)
                    route = read_route() if generation is not None and callable(read_route) else None
                    if (isinstance(route, dict) and route.get("generation") == generation
                            and _tidal_ram.active_prepared_generation == generation
                            and _tidal_ram.active_audio is active and _tidal_ram.preparation is None):
                        data["prepared_output"] = route
                        if route.get("actual") == "source-pages":
                            data["output_bit_depth"] = 8 * tidal_memory.PREPARED_SAMPLE_BYTES[pcm.sample_format]
            resampled = bool(source_rate and source_rate != rate)
            if resampled:
                data["resampling_active"] = True
            if resampled or bits_lost:
                data["bit_perfect_path_confirmed"] = False
                data["bit_perfect_confidence"] = "unconfirmed"
                data["bit_perfect_reason"] = ("Reduced source bit depth to fit the whole track in audio RAM"
                                              if bits_lost else "Resampled to fit the whole track in audio RAM")
    handoff_failure = None
    if queue_sample is None:
        request = _tidal_ram.preparation
        handoff_failure = _tidal_memory_current_handoff_fault(data.get("source"))
    else:
        _, data["queue_index"], data["queue_length"], handoff_failure = queue_sample
    data["tidal_memory_pending"] = bool(request)
    waiting_network = bool(request and request.network_retry)
    data["tidal_memory_waiting_network"] = waiting_network
    if not request and data.get("source") == "tidal":
        fault = _tidal_memory_output_fault(player, track_id, data["last_prepared_output_failure"])
        if fault:
            data.update(playing=False, position=None, playback_state="error", prepared_output_error=fault[0])
    if not request and handoff_failure and data.get("source") in (None, "tidal"):
        failed_id = handoff_failure["track_id"]
        meta = PLAY_QUEUE_META_CACHE.get(failed_id, {}) or {}
        data.update(playing=False, position=handoff_failure.get("resume_position"), playback_state="error", source="tidal",
                    current_track_valid=True, prepared_output=handoff_failure.get("rejection"),
                    prepared_output_error=handoff_failure["reason"])
        if handoff_failure.get("incident"):
            data["last_prepared_output_failure"] = handoff_failure["incident"]
            data.update(output_sample_rate=None, output_bit_depth=None, tidal_prepared_sample_rate=None)
        data["current_track_id" if path == "/status" else "track_id"] = failed_id
        for field in ("title", "artist", "artist_id", "album", "album_id", "cover", "duration"):
            data[field] = meta.get(field)
    if request:
        data["prepared_output"] = None
        data["tidal_memory_keep_current"] = False
        data["tidal_memory_autoplay"] = request.autoplay
        data["tidal_memory_ready"] = request.parked is not None
        meta = PLAY_QUEUE_META_CACHE.get(request.track_id, {}) or {}
        data["tidal_memory_target"] = {"track_id": request.track_id, "title": meta.get("title")}
        data.update(playing=False, position=request.resume_position,
                    playback_state="waiting_network" if waiting_network else "preparing",
                    source="tidal", current_track_valid=True)
        data["current_track_id" if path == "/status" else "track_id"] = request.track_id
        for field in ("title", "artist", "artist_id", "album", "album_id", "cover", "duration"):
            data[field] = meta.get(field)
    route = data.get("prepared_output")
    data["prepared_output_geometry"] = None
    if (not request and not data.get("prepared_output_error") and isinstance(route, dict)
            and route.get("actual") == "source-pages"
            and route.get("generation") is not None):
        data["prepared_output_geometry"] = _prepared_output_geometry(player, route["generation"])
    data["tidal_source_quality"] = None
    if (not request and data.get("source") == "tidal" and data.get("current_track_valid")
            and data.get("playback_state") in ("playing", "paused")):
        data["tidal_source_quality"] = _tidal_memory_source_quality(player, track_id, source_generation)
    # Album queues can contain tracks appended from another release.
    context_type = data.get("context_type")
    if data.get("source") == "tidal" and (context_type == "album" or
            (not context_type and data.get("album_id") and data.get("album"))):
        data["context_type"] = "album"
        data["context_id"] = data.get("album_id")
        data["context_title"] = data.get("album")


def install_eos_hook():
    player   = APP_INSTANCE.player
    original = player._on_eos_callback

    def eos_callback(*args, **kwargs):
        expected = _tidal_ram.selection_state
        tidal_eos = _status_playback_context(player).get("source") == "tidal"
        if (tidal_eos or getattr(player, "prepared_generation", None) is not None) and _tidal_eos_watchdog_consumed(player):
            return
        if tidal_eos:
            if PAUSED_PIPELINE_RELEASED:
                return
            if getattr(player, "prepared_output_failure", None):
                return
            card, device = _alsa_device_numbers(ALSA_DEVICE)
            if card is not None and not os.path.exists(f"/dev/snd/pcmC{card}D{device}p"):
                _tidal_memory_output_lost()
                return
            if _tidal_ram.ram_daily:
                active = _tidal_ram.active_audio
                generation = _tidal_ram.active_prepared_generation
                route = player.get_prepared_output_status() if generation is not None else None
                if not active or not active.pcm or not route or route.get("generation") != generation:
                    return
                if (route.get("actual") != "source-pages" or route.get("completion_known") is not True
                        or route.get("completed_frames") != active.pcm.frames):
                    return
                record_phase("output_ended", active.selection[0])
            _cancel_tidal_eos_watchdog()
        if original:
            original(*args, **kwargs)

        if _tidal_memory_pending() or (tidal_eos and expected != _tidal_ram.selection_state):
            logger.info("Outgoing EOS ignored while the selected TIDAL track prepares")
            return
        logger.info("Player EOS callback advancing queue")
        play_next_track(expected_selection=expected)
        if tidal_eos:
            _publish_tidal_playback_change("end")

    player._on_eos_callback = eos_callback
    player._on_prepared_output_stop = _tidal_playback_output_stopped


def _cancel_idle_release():
    """Cancel any pending DAC idle-release timer."""
    global IDLE_RELEASE_TIMER
    if IDLE_RELEASE_TIMER is not None:
        IDLE_RELEASE_TIMER.cancel()
        IDLE_RELEASE_TIMER = None


def _schedule_idle_release(delay_s=5):
    """Release the DAC after delay_s seconds of inactivity (like squeezelite -C 5)."""
    global IDLE_RELEASE_TIMER, PAUSED_PIPELINE_RELEASED
    PAUSED_PIPELINE_RELEASED = False
    _cancel_idle_release()
    def _do_release():
        global IDLE_RELEASE_TIMER, PAUSED_PIPELINE_RELEASED
        IDLE_RELEASE_TIMER = None
        try:
            if not APP_INSTANCE.player.is_playing():
                player = APP_INSTANCE.player
                # Step 1: stop the pipeline
                player.stop()
                # Step 2: clear exclusive mode flags so the Rust engine
                #         releases the hw:0,0 handle on next set_output call
                player.exclusive_lock_mode = False
                player.bit_perfect_mode    = False
                player.active_rate_switch  = False
                # Step 3: switch to ALSA auto (not exclusive) -- this releases hw:0,0
                #         and parks on a non-exclusive handle the OS can share
                def _release_output():
                    global PAUSED_PIPELINE_RELEASED
                    release_driver = "ALSA" if ALSA_DRIVER == "alsa_mmap" else ALSA_DRIVER
                    player.set_output(release_driver, "default")
                    PAUSED_PIPELINE_RELEASED = True
                    logger.info("DAC released after idle timeout")
                    return False
                GLib.idle_add(_release_output)
        except Exception as e:
            logger.debug("DAC idle release failed: %s", e)
    IDLE_RELEASE_TIMER = threading.Timer(delay_s, _do_release)
    IDLE_RELEASE_TIMER.daemon = True
    IDLE_RELEASE_TIMER.start()


def _player_position_seconds(player=None):
    """Return the current player position as seconds.

    The Rust adapter may expose either a scalar position or a ``(position,
    duration)`` tuple. Normalising here keeps /status, pause capture, and
    resume recovery aligned.
    """
    player = player or (APP_INSTANCE.player if APP_INSTANCE is not None else None)
    if player is None or not hasattr(player, "get_position"):
        return 0.0
    try:
        raw = player.get_position()
        if isinstance(raw, (tuple, list)):
            raw = raw[0] if raw else 0
        return max(0.0, float(raw or 0))
    except Exception:
        return 0.0


def _playback_display_position(position, playback_context=None):
    """Clamp display time to the track duration when available."""
    playback_context = playback_context or {}
    context = playback_context.get("context") if isinstance(playback_context, dict) else {}
    context = context if isinstance(context, dict) else {}
    try:
        duration = float(context.get("duration") or 0.0)
    except Exception:
        duration = 0.0
    try:
        pos = max(0.0, float(position or 0.0))
    except Exception:
        pos = 0.0
    if duration > 0:
        pos = min(pos, duration)
    return pos


def _queue_auto_advance_key(source, current_id, queue_index, title):
    return "|".join([
        str(source or "").lower(),
        str(current_id or ""),
        str(queue_index),
        str(title or ""),
    ])


def _queue_item_source(current_id, meta):
    """Unprefixed historical queue IDs are TIDAL, even with stale metadata."""
    track_id = str(current_id or "").strip()
    return "tidal" if track_id and ":" not in track_id else "unknown"


def _tidal_queue_rows(tracks):
    """Reject foreign queue entries before a fallback command can affect playback."""
    return isinstance(tracks, list) and all(
        isinstance(row, dict)
        and _queue_item_source(row.get("id"), row) == "tidal"
        and str(row.get("source") or "tidal").strip().lower() == "tidal"
        for row in tracks
    )


def _active_queue_auto_advance_snapshot():
    with _QUEUE_LOCK:
        return _active_queue_auto_advance_snapshot_locked()


def _active_queue_auto_advance_snapshot_locked():
    if not PLAY_QUEUE or not (0 <= QUEUE_INDEX < len(PLAY_QUEUE)):
        return None
    queue_index = QUEUE_INDEX
    current_id = str(PLAY_QUEUE[QUEUE_INDEX])
    current_meta = PLAY_QUEUE_META_CACHE.get(current_id, {}) or {}
    source = _queue_item_source(current_id, current_meta)
    title = str(current_meta.get("title") or "")
    if not title:
        context = CURRENT_CONTEXT
        if str((context or {}).get("track_id") or "") == current_id:
            title = str((context or {}).get("title") or "")
    return {
        "source": source,
        "current_id": current_id,
        "queue_index": queue_index,
        "title": title,
        "key": _queue_auto_advance_key(source, current_id, queue_index, title),
        "has_next": queue_index < len(PLAY_QUEUE) - 1,
        "meta": current_meta,
    }


def _arm_queue_auto_advance(source, current_id, queue_index, title):
    global QUEUE_AUTO_ADVANCE_ARMED_KEY, QUEUE_AUTO_ADVANCE_DISARMED_BY_USER
    if str(source or "").lower() != "tidal":
        return
    QUEUE_AUTO_ADVANCE_ARMED_KEY = _queue_auto_advance_key(source, current_id, queue_index, title)
    QUEUE_AUTO_ADVANCE_DISARMED_BY_USER = False
    logger.debug("Queue auto-advance armed: %s", QUEUE_AUTO_ADVANCE_ARMED_KEY)


class _TidalEosWatchdog:
    def __init__(self, player, track_id, queue_key, started_at, audio, generation, duration):
        self.player = player
        self.track_id = track_id
        self.queue_key = queue_key
        self.started_at = started_at
        self.audio = audio
        self.generation = generation
        self.duration = duration
        self.source_id = 0

    @property
    def pcm(self):
        return self.audio.pcm if self.audio else None


_TIDAL_EOS_WATCHDOG_LOCK = threading.RLock()
_TIDAL_EOS_WATCHDOG = None
_TIDAL_EOS_WATCHDOG_ADVANCED = None


def _cancel_tidal_eos_watchdog():
    global _TIDAL_EOS_WATCHDOG
    with _TIDAL_EOS_WATCHDOG_LOCK:
        watch, _TIDAL_EOS_WATCHDOG = _TIDAL_EOS_WATCHDOG, None
        if watch is not None and watch.source_id:
            GLib.source_remove(watch.source_id)


def _tidal_eos_watchdog_consumed(player):
    with _TIDAL_EOS_WATCHDOG_LOCK:
        watch = _TIDAL_EOS_WATCHDOG_ADVANCED
        return (watch is not None and watch.player is player
                and watch.generation == getattr(player, "prepared_generation", None)
                and (watch.generation is not None
                     or (watch.track_id == str(CURRENT_CONTEXT.get("track_id") or "")
                         and watch.started_at == PLAYBACK_START_TIME)))


def _arm_tidal_eos_watchdog(snap):
    global _TIDAL_EOS_WATCHDOG, _TIDAL_EOS_WATCHDOG_ADVANCED
    with _TIDAL_EOS_WATCHDOG_LOCK:
        _cancel_tidal_eos_watchdog()
        _TIDAL_EOS_WATCHDOG_ADVANCED = None
        if not snap or snap["source"] != "tidal" or not PLAYBACK_START_TIME:
            return
        track_id = snap["current_id"]
        if str(CURRENT_CONTEXT.get("track_id") or "") != track_id:
            return
        player = getattr(APP_INSTANCE, "player", None)
        generation = getattr(player, "prepared_generation", None)
        audio = _tidal_ram.active_audio
        if player is None or generation != _tidal_ram.active_prepared_generation:
            return
        if audio and str(audio.selection[0]) != track_id:
            return
        pcm = audio.pcm if audio else None
        duration = pcm.frames / pcm.rate if pcm else float(CURRENT_CONTEXT.get("duration") or 0)
        if duration <= 0:
            return
        started_at = PLAYBACK_START_TIME
        watch = _TidalEosWatchdog(player, track_id, snap["key"], started_at, audio, generation, duration)
        _TIDAL_EOS_WATCHDOG = watch
        # Let the native EOS callback run first. A stalled copy route still
        # uses the established 8s startup suppression when it is sampled.
        delay = max(100, int(1000 * (started_at + duration + 0.5 - time.time())))
        watch.source_id = GLib.timeout_add(delay, _check_tidal_eos_watchdog, watch, True)


def _rebase_tidal_eos_watchdog_after_shuffle(previous):
    """Keep the current playback's deadline when shuffle moves its queue row."""
    global QUEUE_AUTO_ADVANCE_ARMED_KEY
    # The caller holds the watchdog and queue locks in that order.
    watch = _TIDAL_EOS_WATCHDOG
    if (watch is None or previous is None
            or watch.queue_key != previous["key"]
            or watch.queue_key != QUEUE_AUTO_ADVANCE_ARMED_KEY):
        return
    current = _active_queue_auto_advance_snapshot_locked()
    if (current is not None and current["source"] == "tidal"
            and current["current_id"] == watch.track_id):
        watch.queue_key = current["key"]
        QUEUE_AUTO_ADVANCE_ARMED_KEY = watch.queue_key


def _tidal_eos_watchdog_queue(watch):
    player = watch.player
    if (getattr(APP_INSTANCE, "player", None) is not player
            or watch.started_at != PLAYBACK_START_TIME
            or watch.track_id != str(CURRENT_CONTEXT.get("track_id") or "")
            or watch.generation != getattr(player, "prepared_generation", None)
            or watch.generation != _tidal_ram.active_prepared_generation or watch.audio is not _tidal_ram.active_audio
            or _tidal_memory_pending()
            or REPEAT_MODE == "one" or QUEUE_AUTO_ADVANCE_DISARMED_BY_USER or PAUSED_PIPELINE_RELEASED
            or getattr(player, "prepared_output_failure", None) or getattr(player, "output_error", None)):
        return None
    with _TIDAL_EOS_WATCHDOG_LOCK:
        if _TIDAL_EOS_WATCHDOG is not watch or watch.queue_key != QUEUE_AUTO_ADVANCE_ARMED_KEY:
            return None
        snap = _active_queue_auto_advance_snapshot()
        if not snap or snap["key"] != watch.queue_key or not snap["has_next"]:
            return None
    card, device = _alsa_device_numbers(ALSA_DEVICE)
    if card is not None and not os.path.exists(f"/dev/snd/pcmC{card}D{device}p"):
        return None
    return snap


def _tidal_eos_watchdog_evidence(watch):
    playing = bool(watch.player.is_playing())
    if watch.generation is not None:
        route = watch.player.get_prepared_output_status()
        if not route or route.get("generation") != watch.generation:
            return None, False
        if route.get("actual") != "source-pages":
            return None, False
        frames = route.get("completed_frames")
        complete = (not playing and watch.pcm is not None and route.get("completion_known") is True
                    and type(frames) is int and frames == watch.pcm.frames)
        return ("completed-source-frames" if complete else None), playing
    if time.time() - watch.started_at < 8:
        return None, True
    position = _player_position_seconds(watch.player)
    if playing and position > watch.duration + 2:
        return "playing-overrun", False
    if not playing and position > 0 and position >= watch.duration - 0.5:
        return "stopped-near-end", False
    return None, playing


def _check_tidal_eos_watchdog(watch, retry):
    with _TIDAL_EOS_WATCHDOG_LOCK:
        if _TIDAL_EOS_WATCHDOG is not watch:
            return False
        watch.source_id = 0
    reason, check_again = _tidal_eos_watchdog_evidence(watch) if _tidal_eos_watchdog_queue(watch) else (None, False)
    with _TIDAL_EOS_WATCHDOG_LOCK:
        if _TIDAL_EOS_WATCHDOG is watch:
            if reason:
                GLib.idle_add(_advance_tidal_eos_watchdog, watch)
            elif check_again and retry:
                delay = max(2500, int(1000 * (watch.started_at + 8 - time.time())))
                watch.source_id = GLib.timeout_add(delay, _check_tidal_eos_watchdog, watch, False)
            else:
                _cancel_tidal_eos_watchdog()
    return False


def _advance_tidal_eos_watchdog(watch):
    global _TIDAL_EOS_WATCHDOG_ADVANCED
    reason, _ = _tidal_eos_watchdog_evidence(watch) if _tidal_eos_watchdog_queue(watch) else (None, False)
    with _TIDAL_EOS_WATCHDOG_LOCK:
        snap = _tidal_eos_watchdog_queue(watch) if reason else None
        if _TIDAL_EOS_WATCHDOG is watch:
            _cancel_tidal_eos_watchdog()
        if not snap:
            return False
        with _QUEUE_LOCK:
            index = snap["queue_index"] + 1
            if QUEUE_INDEX != index - 1 or index >= len(PLAY_QUEUE) or str(PLAY_QUEUE[index - 1]) != watch.track_id:
                return False
            track_id = str(PLAY_QUEUE[index])
            if _queue_item_source(track_id, PLAY_QUEUE_META_CACHE.get(track_id)) != "tidal":
                return False
        steady_freeze = getattr(watch.player, "_steady_playback_freeze", None)
        if steady_freeze is not None:
            steady_freeze.ended(watch.generation)
        # The cache admits natural continuation only if there is no newer
        # selection, then verifies that request again before starting it.
        if not _tidal_memory_schedule_next(index, track_id, skipped_track_ids=frozenset()):
            return False
        _TIDAL_EOS_WATCHDOG_ADVANCED = watch
    if _tidal_ram.ram_daily:
        record_phase("output_ended", watch.track_id)
    logger.info("TIDAL near-end fallback advancing track=%s generation=%s reason=%s",
                watch.track_id, watch.generation, reason)
    _publish_tidal_playback_change("overrun")
    return False


def _arm_active_queue_auto_advance():
    snap = _active_queue_auto_advance_snapshot()
    if snap:
        _arm_queue_auto_advance(snap["source"], snap["current_id"], snap["queue_index"], snap["title"])
    _arm_tidal_eos_watchdog(snap)


def _disarm_queue_auto_advance(reason):
    global QUEUE_AUTO_ADVANCE_ARMED_KEY, QUEUE_AUTO_ADVANCE_DISARMED_BY_USER
    _cancel_tidal_eos_watchdog()
    if QUEUE_AUTO_ADVANCE_ARMED_KEY:
        logger.debug("Queue auto-advance disarmed: reason=%s key=%s", reason, QUEUE_AUTO_ADVANCE_ARMED_KEY)
    QUEUE_AUTO_ADVANCE_ARMED_KEY = ""
    QUEUE_AUTO_ADVANCE_DISARMED_BY_USER = True


def _set_playback_clock_position(position):
    global PLAYBACK_START_TIME
    pos = max(0.0, float(position or 0))
    PLAYBACK_START_TIME = time.time() - pos


def _resume_position_for_track(track_id):
    if not track_id:
        return 0.0
    if PAUSED_PLAYBACK_TRACK_ID and str(PAUSED_PLAYBACK_TRACK_ID) == str(track_id):
        return max(0.0, float(PAUSED_PLAYBACK_POSITION or 0))
    return 0.0


def _current_context_track_id():
    context = CURRENT_CONTEXT
    return str((context or {}).get("track_id") or "")


def _resume_loaded_pipeline(player, resume_position, reason):
    """Resume the currently loaded pipeline and repair its cursor if needed."""
    global PAUSED_PIPELINE_RELEASED
    try:
        player.play()
        if getattr(player, "prepared_output_failure", None):
            return False
        PAUSED_PIPELINE_RELEASED = False
        if float(resume_position or 0) > 0:
            GLib.timeout_add(150, lambda: _seek_resume_position(resume_position))
        else:
            _set_playback_clock_position(0)
        logger.info("%s resumed loaded pipeline at %.3fs", reason, float(resume_position or 0))
        return True
    except Exception as e:
        logger.warning("%s loaded-pipeline resume failed: %s", reason, e)
        return False



def _resume_seek_reassert_play(position):
    """After a resume seek, reassert play once.

    Some ALSA mmap/Rust resume paths restore the cursor correctly but remain
    silent until play() is pressed again. This mirrors that second Play press
    without changing DAC release timing or Rust/audio internals.
    """
    try:
        player = APP_INSTANCE.player if APP_INSTANCE is not None else None
        if player is None or not hasattr(player, "play"):
            return False
        # If the user has paused again, do not restart playback behind them.
        try:
            if hasattr(player, "is_playing") and not player.is_playing():
                return False
        except Exception:
            pass
        player.play()
        logger.info("Resume seek reasserted playback at %.3fs", float(position or 0))
    except Exception as e:
        logger.debug("Resume seek playback reassert failed: %s", e)
    return False

def _seek_resume_position(position, attempts=8):
    pos = max(0.0, float(position or 0))
    if pos <= 0:
        _set_playback_clock_position(0)
        return False
    try:
        player = APP_INSTANCE.player
        if player is not None and hasattr(player, "seek"):
            try:
                if hasattr(player, "pause"):
                    player.pause()
                    logger.info("Resume seek pre-pause before restore %.3fs", pos)
            except Exception as pe:
                logger.debug("Resume seek pre-pause failed: %s", pe)

            def _do_resume_seek():
                try:
                    player.seek(pos)
                    _set_playback_clock_position(pos)
                    logger.info("Resume seek restored paused position %.3fs", pos)
                except Exception as se:
                    logger.debug("Resume seek attempt failed: %s", se)
                    if attempts > 0:
                        GLib.timeout_add(350, lambda: _seek_resume_position(pos, attempts - 1))
                    return False

                def _resume_after_seek():
                    try:
                        if hasattr(player, "play"):
                            player.play()
                        try:
                            playing = bool(player.is_playing()) if hasattr(player, "is_playing") else None
                        except Exception:
                            playing = None
                        logger.info(
                            "Resume seek delayed playback start at %.3fs playing=%s",
                            pos,
                            playing,
                        )
                    except Exception as re:
                        logger.debug("Resume seek delayed playback start failed: %s", re)
                    return False

                GLib.timeout_add(650, _resume_after_seek)
                GLib.timeout_add(1250, lambda p=pos: _resume_seek_reassert_play(p))
                return False

            GLib.timeout_add(150, _do_resume_seek)
            return False
    except Exception as e:
        logger.debug("Resume seek scheduling failed: %s", e)
    if attempts > 0:
        GLib.timeout_add(350, lambda: _seek_resume_position(pos, attempts - 1))
    return False


def _quality_badge(track):
    """Return a short display string for the track quality.

    TIDAL's legacy HIGH tier is lossy. A sample rate alone says nothing
    about the codec, and the catalogue cannot guarantee a playback offer.
    """
    quality = getattr(track, "audio_quality", None)
    tier = str(getattr(quality, "value", quality) or "").strip().upper().rsplit(".", 1)[-1]
    if tier in ("HIGH", "HIGH_320", "LOW", "LOW_320K", "LOW_96K"):
        return None
    try:
        bd = int(getattr(track, "bit_depth",   0) or 0)
        sr = int(getattr(track, "sample_rate", 0) or 0)
        if bd >= 24 or (bd >= 16 and sr > 48000):
            return "HI-RES"
        if bd == 16:
            return "CD"
    except (ValueError, TypeError, OverflowError):
        pass

    if tier in ("HI_RES_LOSSLESS", "HI_RES", "MASTER"):
        return "HI-RES"
    if tier in ("LOSSLESS", "HIGH_LOSSLESS"):
        return "CD"
    return None


def _tidal_track_artist_fields(track):
    primary = getattr(track, "artist", None)
    artists = {}
    for artist in [primary, *(getattr(track, "artists", None) or [])]:
        artist_id = _safe_str(getattr(artist, "id", ""))
        if artist_id and artist_id not in artists:
            artists[artist_id] = {"id": artist_id, "name": _safe_str(getattr(artist, "name", ""))}
    return {"artist_id": next(iter(artists), ""), "artists": list(artists.values())}


def _build_track_list(tracks, show_artist=False):
    """Build and return track list data for the browser.
    Does NOT touch PLAY_QUEUE -- queue is populated exclusively via
    POST /tidal/queue/replace so browsing never disrupts playback."""
    data = []
    for position, t in enumerate(tracks, start=1):
        artist_name = ""
        if show_artist:
            try:
                artist_name = _safe_str(t.artist.name) if getattr(t, "artist", None) else ""
            except Exception:
                artist_name = ""
        cover_url = TidalBackend.catalog_artwork(t)
        data.append({
            "id":           t.id,
            "title":        _safe_str(t.name),
            "artist":       artist_name,
            **_tidal_track_artist_fields(t),
            "album_id":     _safe_str(getattr(getattr(t, "album", None), "id", None)),
            "duration":     t.duration,
            "track_number": position,
            "cover":        cover_url,
            "quality":      _quality_badge(t)
        })
        if getattr(t, "allow_streaming", None) is False:
            data[-1]["playable"] = False
    return data


_STREAMING_PLAYLIST_MAX_TRACKS = 10000
_TIDAL_COMPLETE_PLAYLIST_PAGE_SIZE = 100


def _playlist_declared_track_count(playlist_obj):
    """Return a trustworthy non-negative provider count where exposed."""
    if playlist_obj is None:
        return None

    for attr in (
        "num_tracks",
        "numberOfTracks",
        "number_of_tracks",
        "number_of_items",
    ):
        try:
            value = getattr(playlist_obj, attr, None)
        except Exception:
            continue

        if value is None or isinstance(value, bool):
            continue

        try:
            count = int(value)
        except (TypeError, ValueError):
            continue

        if count >= 0:
            return count

    return None


def _complete_streaming_playlist_payload(
    provider,
    playlist_id,
    *,
    tidal_backend=None,
):
    """Resolve one logical streaming playlist independently of UI pagination.

    The returned track inventory is complete for the provider snapshot used
    during this request.  It never derives playback inventory from rendered
    browser rows and does not mutate the shared queue.
    """
    provider = str(provider or "").strip().lower()
    playlist_id = str(playlist_id or "").strip()

    if provider != "tidal":
        raise ValueError("Provider must be tidal.")

    if (
        not playlist_id
        or len(playlist_id) > 512
        or any(
            ord(char) < 32 or ord(char) == 127
            for char in playlist_id
        )
    ):
        raise ValueError("Playlist ID is invalid.")

    if tidal_backend is None:
        raise RuntimeError("TIDAL playlist service is unavailable.")

    playlist_obj = None
    session = getattr(tidal_backend, "session", None)

    if session is not None and hasattr(session, "playlist"):
        try:
            playlist_obj = session.playlist(playlist_id)
        except Exception as exc:
            raise RuntimeError(
                "TIDAL playlist could not be resolved."
            ) from exc

    declared_total = _playlist_declared_track_count(
        playlist_obj
    )

    playlist_name = ""
    if playlist_obj is not None:
        try:
            playlist_name = _safe_str(
                getattr(playlist_obj, "name", "")
                or getattr(playlist_obj, "title", "")
                or ""
            )
        except Exception:
            playlist_name = ""

    creator = getattr(playlist_obj, "creator", None)
    playlist_creator = _safe_str(
        getattr(creator, "name", "") or getattr(creator, "username", "")
    )
    playlist_editable = False
    if (
        playlist_obj is not None
        and hasattr(
            tidal_backend,
            "_is_owned_user_playlist",
        )
    ):
        try:
            playlist_editable = bool(
                tidal_backend._is_owned_user_playlist(
                    playlist_obj
                )
            )
        except Exception:
            playlist_editable = False

    page_target = (
        playlist_obj
        if playlist_obj is not None
        else playlist_id
    )

    occurrence_reader = getattr(tidal_backend, "get_playlist_occurrence_items", None)
    track_occurrences = (
        playlist_editable
        and callable(occurrence_reader)
        and callable(getattr(playlist_obj, "items", None))
    )
    declared_items = declared_total
    if track_occurrences and declared_total is not None:
        declared_items += max(0, getattr(playlist_obj, "num_videos", 0) or 0)

    raw_tracks = []
    item_indices = []
    playlist_revision = None
    offset = 0

    while True:
        if offset >= _STREAMING_PLAYLIST_MAX_TRACKS:
            raise RuntimeError(
                "TIDAL playlist exceeds the supported track limit."
            )

        if track_occurrences:
            page = occurrence_reader(
                playlist_obj, limit=_TIDAL_COMPLETE_PLAYLIST_PAGE_SIZE, offset=offset
            )
            revision = getattr(playlist_obj, "_etag", None)
            if offset and revision != playlist_revision:
                raise RuntimeError("TIDAL playlist changed while loading. Retry the playlist.")
            playlist_revision = revision
        else:
            page = tidal_backend.get_playlist_tracks_page(
                page_target, limit=_TIDAL_COMPLETE_PLAYLIST_PAGE_SIZE, offset=offset
            )

        if page is None:
            page = []

        if not isinstance(page, list):
            try:
                page = list(page)
            except Exception as exc:
                raise RuntimeError(
                    "TIDAL playlist page is invalid."
                ) from exc

        if len(page) > _TIDAL_COMPLETE_PLAYLIST_PAGE_SIZE:
            raise RuntimeError(
                "TIDAL playlist page exceeded its requested limit."
            )

        if not page:
            if (
                declared_items is not None
                and offset < declared_items
            ):
                raise RuntimeError(
                    "TIDAL playlist pagination ended before "
                    "the declared track count."
                )
            break

        if (
            offset + len(page)
            > _STREAMING_PLAYLIST_MAX_TRACKS
        ):
            raise RuntimeError(
                "TIDAL playlist exceeds the supported track limit."
            )

        for item_index, track in enumerate(page, start=offset):
            if track is not None:
                raw_tracks.append(track)
                item_indices.append(item_index)
        offset += len(page)

        if declared_items is not None:
            if offset > declared_items:
                raise RuntimeError(
                    "TIDAL playlist returned more tracks "
                    "than its declared track count."
                )

            if offset == declared_items:
                break

            # A provider may cap a response below the requested page
            # size.  When it has declared that more tracks exist, keep
            # resolving from the logical offset instead of treating the
            # short response as end-of-playlist.
            continue

        if len(page) < _TIDAL_COMPLETE_PLAYLIST_PAGE_SIZE:
            break

    if track_occurrences and declared_total is not None and len(raw_tracks) != declared_total:
        raise RuntimeError("TIDAL playlist track count changed while loading. Retry the playlist.")

    tracks = _build_track_list(
        raw_tracks,
        show_artist=True,
    )

    for track, item_index in zip(tracks, item_indices):
        if playlist_revision:
            track["playlist_item_index"] = item_index
        track["source"] = "tidal"
        track["provider_track_id"] = str(
            track.get("id", "")
        )

    return {
        "ok": True,
        "provider": "tidal",
        "source": "tidal",
        "playlist_id": playlist_id,
        "playlist_name": playlist_name,
        "playlist_creator": playlist_creator,
        "playlist_editable": playlist_editable,
        "playlist_revision": playlist_revision,
        "collection_cover": TidalBackend.catalog_artwork(playlist_obj),
        "collection_cover_fallback": TidalBackend.catalog_artwork(playlist_obj, playlist_wide=True),
        "declared_total": declared_total,
        "total": len(tracks),
        "complete": True,
        "tracks": tracks,
    }

def _rebuild_queue_from_cache(cached_data):
    """No-op kept for call-site compatibility. Queue is populated via POST only.
    Browsing a cached album/playlist no longer disrupts playback."""
    pass


def _tidal_pause_payload():
    global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID
    preparing = _tidal_memory_set_intent(False)
    if preparing is not None:
        return preparing
    _invalidate_tidal_stream_resolution("user-pause")
    _disarm_queue_auto_advance("user-pause")
    player = APP_INSTANCE.player
    playback_context = _status_playback_context(player)
    current_track_id = playback_context.get("current_track_id")
    pause_source = str(playback_context.get("source") or "").lower()
    failure = _tidal_memory_current_handoff_fault(playback_context.get("source"))
    if failure:
        return _tidal_memory_output_error_payload((failure["reason"], failure["generation"]), failure["track_id"],
                                                  position=failure.get("resume_position"))
    pause_generation = _MAINTENANCE_PAUSE.generation() if pause_source == "tidal" and current_track_id else None
    prepared_generation = getattr(player, "prepared_generation", None)
    if pause_generation is not None:
        fault = _tidal_memory_output_fault(player, current_track_id)
        if fault:
            _cancel_idle_release()
            return _tidal_memory_output_error_payload(fault, current_track_id)
    if (pause_source == "tidal" and current_track_id
            and PAUSED_PLAYBACK_TRACK_ID == str(current_track_id) and not player.is_playing()):
        return {"result": "paused", "position": PAUSED_PLAYBACK_POSITION}
    raw_paused_position = _player_position_seconds(player)
    paused_position = _playback_display_position(raw_paused_position, playback_context)
    try:
        if (pause_generation is not None and prepared_generation is not None
                and prepared_generation != player.prepared_generation):
            return {"result": "superseded"}
        APP_INSTANCE.player.pause()
    except Exception as e:
        logger.warning("Pause failed: %s", e)
    else:
        if pause_generation is not None:
            if prepared_generation is not None and prepared_generation != player.prepared_generation:
                return {"result": "superseded"}
            fault = _tidal_memory_output_fault(player, current_track_id)
            if fault:
                _cancel_idle_release()
                return _tidal_memory_output_error_payload(fault, current_track_id)
            if prepared_generation is not None:
                route = player.get_prepared_output_status()
                rate = getattr(player, "prepared_output_rate", None)
                if prepared_generation != player.prepared_generation:
                    return {"result": "superseded"}
                if (route and route.get("generation") == prepared_generation and route.get("completion_known")
                        and route.get("actual") == "source-pages" and rate):
                    paused_position = route["completed_frames"] / rate
            if not getattr(player, "output_error", None):
                _MAINTENANCE_PAUSE.pause(str(current_track_id), generation=pause_generation)
                if _tidal_ram.ram_daily:
                    record_phase("output_paused", current_track_id)
    PAUSED_PLAYBACK_POSITION = paused_position
    PAUSED_PLAYBACK_TRACK_ID = str(current_track_id or "")
    if pause_source == "tidal":
        _cancel_idle_release()
    else:
        _schedule_idle_release(5)

    return {"result": "paused", "position": PAUSED_PLAYBACK_POSITION}


def _tidal_resume_payload():
    global PAUSED_PIPELINE_RELEASED, PAUSED_PLAYBACK_TRACK_ID
    preparing = _tidal_memory_set_intent(True)
    if preparing is not None:
        return preparing
    was_released = bool(PAUSED_PIPELINE_RELEASED)
    player = APP_INSTANCE.player
    playback_context = _status_playback_context(player)
    current_track_id = playback_context.get("current_track_id")
    failure = _tidal_memory_current_handoff_fault(playback_context.get("source"))
    if failure:
        if failure.get("rejection"):
            return _tidal_memory_retry_rejected_output(failure)
        return _tidal_memory_output_error_payload(
            (failure["reason"], failure["generation"]), failure["track_id"],
        )
    prepared_generation = getattr(player, "prepared_generation", None)
    fault = None
    if playback_context.get("source") == "tidal":
        fault = _tidal_memory_output_fault(player, current_track_id)
        if fault and TIDAL_DEFERRED_SEEK_ID != str(current_track_id):
            return _tidal_memory_output_error_payload(fault, current_track_id)
    resume_position = _resume_position_for_track(current_track_id)
    if not playback_context.get("current_track_valid"):
        with _QUEUE_LOCK:
            queue_index = QUEUE_INDEX if PLAY_QUEUE and 0 <= QUEUE_INDEX < len(PLAY_QUEUE) else None
            track_id = str(PLAY_QUEUE[queue_index]) if queue_index is not None else None
            queue_source = _queue_item_source(track_id, PLAY_QUEUE_META_CACHE.get(track_id)) if track_id else None
        if queue_index is not None and queue_source == "tidal":
            try:
                _require_audio_output_for_playback("resume")
            except AudioOutputUnavailable as e:
                payload = e.to_payload()
                payload["result"] = "idle"
                return payload
            _cancel_idle_release()
            request = _tidal_ram.begin_preparation(queue_index, track_id, defer_queue_index=True, only_if_idle=True)
            if request is None:
                return _tidal_memory_set_intent(True) or {"result": "preparing", "playing": False}
            return _tidal_memory_schedule_play(request)
        return {"result": "idle", "position": 0}
    try:
        if was_released and playback_context.get("source") == "tidal":
            _reresolve_saved_audio_output_binding()
        _require_audio_output_for_playback("resume")
    except AudioOutputUnavailable as e:
        payload = e.to_payload()
        payload["result"] = "idle"
        return payload
    if playback_context.get("source") == "tidal":
        _MAINTENANCE_PAUSE.clear()
    _cancel_idle_release()

    try:
        with _QUEUE_LOCK:
            _tidal_reload_index = (
                QUEUE_INDEX
                if PLAY_QUEUE and 0 <= QUEUE_INDEX < len(PLAY_QUEUE)
                and str(PLAY_QUEUE[QUEUE_INDEX]) == str(current_track_id or "")
                else None
            )
        if _tidal_reload_index is not None:
            reload_for_saved_mode = False
            loaded_config = getattr(player, "get_loaded_prepared_output_config", None)
            if callable(loaded_config) and PAUSED_PLAYBACK_TRACK_ID == str(current_track_id) and not player.is_playing():
                loaded = loaded_config()
                if loaded is not None:
                    reload_for_saved_mode = loaded["mode"] != "source-pages"
            if not was_released and not reload_for_saved_mode and TIDAL_DEFERRED_SEEK_ID != str(current_track_id):
                try:
                    _tidal_player = APP_INSTANCE.player if APP_INSTANCE is not None else player
                    if _tidal_player is not None and hasattr(_tidal_player, "play"):
                        if prepared_generation is not None and prepared_generation != _tidal_player.prepared_generation:
                            return {"result": "superseded"}
                        _tidal_player.play()
                        if prepared_generation is not None and prepared_generation != _tidal_player.prepared_generation:
                            return {"result": "superseded"}
                        fault = _tidal_memory_output_fault(_tidal_player, current_track_id)
                        if fault:
                            return _tidal_memory_output_error_payload(fault, current_track_id)
                        refused = _tidal_memory_reject_loaded_resume(
                            _tidal_player, _tidal_reload_index, current_track_id, resume_position, prepared_generation,
                        )
                        if refused is not None:
                            return refused
                        if _tidal_ram.ram_daily:
                            record_phase("output_resumed", current_track_id)
                        PAUSED_PLAYBACK_TRACK_ID = None
                        PAUSED_PIPELINE_RELEASED = False
                        _set_playback_clock_position(resume_position)
                        logger.info(
                            "Tidal short resume uses loaded pipeline: index=%s position=%.3fs was_released=%s",
                            _tidal_reload_index,
                            float(resume_position or 0),
                            was_released,
                        )
                        _arm_active_queue_auto_advance()
                        return {"result": "playing", "source": "tidal", "position": resume_position}
                except Exception as e:
                    logger.warning("Tidal short loaded-pipeline resume failed; falling back to clean reload: %s", e)
            logger.info(
                "Tidal resume uses clean queue reload: index=%s position=%.3fs was_released=%s",
                _tidal_reload_index,
                float(resume_position or 0),
                was_released,
            )
            request = _tidal_ram.begin_preparation(
                _tidal_reload_index, current_track_id, defer_queue_index=True, only_if_idle=True,
            )
            if request is None:
                return _tidal_memory_set_intent(True) or {"result": "preparing", "playing": False}
            request.resume_position = resume_position
            return {
                **_tidal_memory_schedule_play(request),
                "accepted_target": _tidal_playback_target(current_track_id, request),
            }
        else:
            if fault:
                return _tidal_memory_output_error_payload(fault, current_track_id)
            logger.info(
                "Tidal resume clean reload unavailable; falling back to loaded pipeline position=%.3fs was_released=%s",
                float(resume_position or 0),
                was_released,
            )
            _resume_loaded_pipeline(player, resume_position, "Tidal")
            fault = _tidal_memory_output_fault(player, current_track_id)
            if fault:
                return _tidal_memory_output_error_payload(fault, current_track_id)
        _arm_active_queue_auto_advance()
    except Exception as e:
        logger.warning("Resume failed: %s", e)
    return {"result": "playing", "position": resume_position}


def _tidal_next_payload(expected_target=None):
    waiting = _tidal_memory_navigate(1, expected_target)
    if waiting is not None:
        return waiting
    _invalidate_tidal_stream_resolution("user-next")
    try:
        _require_audio_output_for_playback("next track")
    except AudioOutputUnavailable as e:
        return e.to_payload()
    GLib.idle_add(play_next_track)
    return {"result": "next"}


def _tidal_prev_payload(expected_target=None):
    waiting = _tidal_memory_navigate(-1, expected_target)
    if waiting is not None:
        return waiting
    _invalidate_tidal_stream_resolution("user-previous")
    try:
        _require_audio_output_for_playback("previous track")
    except AudioOutputUnavailable as e:
        return e.to_payload()
    prev_index = max(0, QUEUE_INDEX - 1)
    GLib.idle_add(lambda: play_queue_index(prev_index))
    return {"result": "prev", "index": prev_index}


_seek_arrivals = threading.Condition()
_seek_transport_lock = threading.Lock()
_remote_transport_lock = threading.Lock()
_latest_seek = None


def _tidal_seek_payload(position, publish_cursor=None, *, expected_target=None):
    global _latest_seek
    if expected_target is not None and _current_playback_target() != expected_target:
        return _playback_target_changed()
    if _tidal_memory_blocks_seek():
        return {"ok": False, "error": "tidal_memory_preparing"}
    request = object()
    track = (QUEUE_INDEX, CURRENT_CONTEXT.get("track_id"))
    with _seek_arrivals:
        _latest_seek = request
        _seek_arrivals.notify_all()
        # A single touchscreen gesture can submit two nearby positions.
        if _seek_arrivals.wait_for(lambda: _latest_seek is not request, timeout=0.12):
            return {"ok": False, "error": "seek_superseded"}
    # The mmap pause / seek / resume sequence must run as one operation.
    with _seek_transport_lock:
        with _seek_arrivals:
            if expected_target is not None and _current_playback_target() != expected_target:
                return _playback_target_changed()
            if _latest_seek is not request or track != (QUEUE_INDEX, CURRENT_CONTEXT.get("track_id")):
                return {"ok": False, "error": "seek_superseded"}
            if _tidal_memory_blocks_seek():
                return {"ok": False, "error": "tidal_memory_preparing"}
        result = (
            _apply_tidal_seek(position) if expected_target is None
            else _apply_tidal_seek(position, expected_target=expected_target)
        )
        if publish_cursor is not None and result.get("source") == "tidal" and result.get("ok"):
            # Preserve the commit order even if a previous HTTP response is
            # blocked while another device completes its seek.
            publish_cursor(_publish_tidal_playback_change("seek", seek=True))
        return result


def _apply_tidal_seek(position, *, expected_target=None):
    global PAUSED_PLAYBACK_POSITION, PAUSED_PLAYBACK_TRACK_ID
    def target_changed():
        return expected_target is not None and _current_playback_target() != expected_target

    if target_changed():
        return _playback_target_changed()
    try:
        target = float(position or 0)
    except Exception:
        target = 0.0
    target = max(0.0, target)
    player = APP_INSTANCE.player
    playback_context = _status_playback_context(player)
    failure = _tidal_memory_current_handoff_fault(playback_context.get("source"))
    if failure:
        payload = _tidal_memory_output_error_payload(
            (failure["reason"], failure["generation"]), failure["track_id"], position=failure.get("resume_position"),
        )
        return {**payload, "ok": False}
    source = str(playback_context.get("source") or "").lower()
    context = playback_context.get("context") or {}
    current_track_id = playback_context.get("current_track_id")
    title = str(context.get("title") or "")
    duration = float(context.get("duration") or 0)
    context_type = str(context.get("context_type") or CURRENT_CONTEXT.get("context_type") or "")
    logger.info(
        "SEEK REQUEST received: source=%s, context_type=%s, duration=%.1f, pos=%.1f",
        source,
        context_type,
        duration,
        target,
    )
    if duration <= 0:
        logger.info("Seek ignored: non-seekable stream duration=%.1f source=%s", duration, source)
        return {
            "ok": False,
            "error": "no_seekable_duration",
            "position": 0,
            "duration": duration,
            "playing": bool(player.is_playing()),
            "source": source,
            "current_track_id": current_track_id,
            "queue_index": QUEUE_INDEX,
        }
    if source != "tidal" or not playback_context.get("current_track_valid"):
        return {
            "ok": False,
            "error": "no_seekable_track",
            "position": 0,
            "duration": duration,
            "playing": bool(player.is_playing()),
            "source": source,
            "current_track_id": current_track_id,
            "queue_index": QUEUE_INDEX,
        }
    if duration > 0:
        target = max(0.0, min(target, duration))
    if _tidal_ram.ram_daily and source == "tidal":
        active = _tidal_ram.active_audio
        if active and active.pcm and active.selection[0] == str(current_track_id):
            target = _tidal_memory_playable_position(target, active.pcm)
    global TIDAL_DEFERRED_SEEK_ID
    if source == "tidal" and (PAUSED_PIPELINE_RELEASED or not player.is_playing()):
        _cancel_tidal_eos_watchdog()
        PAUSED_PLAYBACK_POSITION = target
        PAUSED_PLAYBACK_TRACK_ID = str(current_track_id)
        TIDAL_DEFERRED_SEEK_ID = str(current_track_id)
        return {"ok": True, "result": "ok", "position": target, "duration": duration,
                "playing": False, "source": source, "current_track_id": current_track_id, "queue_index": QUEUE_INDEX}
    was_playing = bool(player.is_playing())
    raw_before = _player_position_seconds(player)
    start_age = time.time() - float(PLAYBACK_START_TIME) if PLAYBACK_START_TIME else 0.0
    logger.info(
        "Player seek request source=%s index=%s title=%s current_id=%s target=%.1f duration=%.1f was_playing=%s raw_before=%.1f start_age=%.1f armed_key=%s",
        source,
        QUEUE_INDEX,
        title,
        current_track_id,
        target,
        duration,
        was_playing,
        raw_before,
        start_age,
        QUEUE_AUTO_ADVANCE_ARMED_KEY,
    )
    if not hasattr(player, "seek"):
        return {
            "ok": False,
            "error": "seek_unsupported",
            "position": raw_before,
            "duration": duration,
            "playing": was_playing,
            "source": source,
            "current_track_id": current_track_id,
            "queue_index": QUEUE_INDEX,
        }
    if source == "tidal":
        _cancel_tidal_eos_watchdog()
    resumed = False
    mmap_seek_state_machine = bool(
        was_playing
        and ALSA_DRIVER == "alsa_mmap"
    )
    try:
        if mmap_seek_state_machine:
            # Active FLUSH seeks can strand the custom mmap writer with the
            # transport reporting Playing but no PCM data reaching ALSA.
            #
            # Reuse SROVA's proven user Pause -> paused Seek -> Resume state
            # transitions instead of imitating them with raw player calls.
            # These helpers preserve paused-position state, queue
            # auto-advance, DAC idle-release handling, TIDAL stream-resolution
            # invalidation and playback-clock state.
            if target_changed():
                return _playback_target_changed()
            pause_payload = _tidal_pause_payload()
            if target_changed() or pause_payload.get("result") == "superseded":
                return _playback_target_changed()
            if pause_payload.get("error"):
                return {**pause_payload, "ok": False}
            time.sleep(0.35)
            if target_changed():
                return _playback_target_changed()

            try:
                pause_settled = not bool(player.is_playing())
            except Exception as pe:
                logger.warning(
                    "ALSA mmap manual seek could not verify paused state: %s",
                    pe,
                )
                pause_settled = False

            if not pause_settled:
                logger.warning(
                    "ALSA mmap manual seek could not enter player paused state "
                    "target=%.1f",
                    target,
                )
                try:
                    _tidal_resume_payload()
                except Exception as re:
                    logger.warning(
                        "ALSA mmap seek pause-failure recovery failed: %s",
                        re,
                    )
                return {
                    "ok": False,
                    "error": "seek_pause_failed",
                    "position": raw_before,
                    "duration": duration,
                    "playing": True,
                    "source": source,
                    "current_track_id": current_track_id,
                    "queue_index": QUEUE_INDEX,
                }

            logger.info(
                "ALSA mmap manual seek entered player paused state target=%.1f",
                target,
            )

        if expected_target is not None:
            # The prepared loader uses this lock for native load. Release
            # it before the transport settle sleeps or any I/O.
            with _tidal_ram.state_lock:
                if (APP_INSTANCE.player is not player or _tidal_ram.preparation is not None
                        or str(CURRENT_CONTEXT.get("track_id")) != str(current_track_id)
                        or _tidal_playback_target(current_track_id) != expected_target):
                    return _playback_target_changed()
                result = player.seek(target)
        else:
            result = player.seek(target)

        if mmap_seek_state_machine:
            PAUSED_PLAYBACK_POSITION = target
            PAUSED_PLAYBACK_TRACK_ID = str(current_track_id or "")
            _disarm_queue_auto_advance("seek-while-paused")

            time.sleep(0.35)
            if target_changed():
                return _playback_target_changed()
            resume_payload = _tidal_resume_payload() or {}
            accepted_target = resume_payload.get("accepted_target")
            if accepted_target:
                if _current_playback_target() != accepted_target:
                    return _playback_target_changed()
                return {
                    **resume_payload, "ok": True, "duration": duration,
                    "current_track_id": current_track_id, "queue_index": QUEUE_INDEX,
                }
            if target_changed() or resume_payload.get("result") == "superseded":
                return _playback_target_changed()
            if resume_payload.get("error"):
                return {**resume_payload, "ok": False}
            resumed = (
                str(resume_payload.get("result") or "").lower()
                == "playing"
            )
        elif was_playing:
            try:
                player.play()
                resumed = True
            except Exception as pe:
                logger.warning("Seek resume play failed: %s", pe)

        if target_changed():
            return _playback_target_changed()
        raw_after = _player_position_seconds(player)
        playing_after = bool(player.is_playing())

        # A stock mmap Resume may legitimately return "playing" before the
        # underlying player/ALSA writer reports Playing/RUNNING. Preserve the
        # original user intent during that short reopen window instead of
        # converting the seek into a paused state.
        response_playing = (
            bool(resumed)
            if mmap_seek_state_machine
            else playing_after
        )

        if response_playing:
            _set_playback_clock_position(target)
        else:
            PAUSED_PLAYBACK_POSITION = target
            PAUSED_PLAYBACK_TRACK_ID = str(current_track_id or "")

        if was_playing and response_playing:
            _arm_active_queue_auto_advance()
        elif not response_playing:
            _disarm_queue_auto_advance("seek-while-paused")

        logger.info(
            "Player seek complete source=%s index=%s title=%s target=%.1f duration=%.1f raw_after=%.1f playing_after=%s response_playing=%s resumed=%s result=%s start_time=%.3f armed_key=%s",
            source,
            QUEUE_INDEX,
            title,
            target,
            duration,
            raw_after,
            playing_after,
            response_playing,
            resumed,
            str(result),
            float(PLAYBACK_START_TIME or 0),
            QUEUE_AUTO_ADVANCE_ARMED_KEY,
        )
        return {
            "ok": True,
            "result": "ok",
            "position": target,
            "duration": duration,
            "playing": response_playing,
            "source": source,
            "current_track_id": current_track_id,
            "queue_index": QUEUE_INDEX,
            "resumed": resumed,
        }
    except Exception as e:
        logger.warning("Seek failed: %s", e)
        recovery_playing = False
        if mmap_seek_state_machine:
            try:
                time.sleep(0.35)
                recovery_payload = _tidal_resume_payload() or {}
                recovery_playing = (
                    str(recovery_payload.get("result") or "").lower()
                    == "playing"
                )
                logger.info(
                    "ALSA mmap failed seek restored player playback state "
                    "position=%.1f playing=%s",
                    raw_before,
                    recovery_playing,
                )
            except Exception as re:
                logger.warning(
                    "ALSA mmap failed seek could not restore playback "
                    "state: %s",
                    re,
                )
        return {
            "ok": False,
            "error": str(e),
            "position": raw_before,
            "duration": duration,
            "playing": (
                recovery_playing
                if mmap_seek_state_machine
                else bool(player.is_playing())
            ),
            "source": source,
            "current_track_id": current_track_id,
            "queue_index": QUEUE_INDEX,
        }


def _safe_artwork(backend, obj, size=320):
    try:
        return backend.get_artwork_url(obj, size) or ""
    except Exception:
        return ""


def _safe_str(value, fallback=""):
    """Safely convert a tidalapi attribute to a string.
    Guards against callable values (e.g. bound methods returned instead of
    plain strings by some tidalapi object types) -- fix from hiresTI v1.7.2.
    """
    if value is None:
        return fallback
    if callable(value):
        try:
            value = value()
        except Exception:
            return fallback
    return str(value or fallback)


def _tidal_search_words(text):
    text = unicodedata.normalize("NFKC", _safe_str(text)).casefold()
    return re.findall(r"[^\W_]+", text)


def _tidal_search_rank(row, words):
    name = _tidal_search_words(row.get("name"))
    artist = _tidal_search_words(row.get("artist") or row.get("creator"))
    if words in (name, artist + name, name + artist):
        return 0
    text = " ".join(artist + name)
    return 1 if all(word in text for word in words) else 2


def _tidal_search_unique(rows, words):
    return sorted(_tidal_search_dedupe(rows), key=lambda row: _tidal_search_rank(row, words))


def _tidal_search_dedupe(rows):
    unique = {}
    for row in rows:
        native_id = _safe_str(row.get("id"))
        if native_id and native_id not in unique:
            unique[native_id] = row
    return list(unique.values())


def _tidal_search_playlist_row(backend, playlist):
    if isinstance(playlist, dict):
        return {
            "id": playlist.get("id"),
            "name": _safe_str(playlist.get("name")),
            "creator": _safe_str(playlist.get("creator")),
            "image_url": TidalBackend.catalog_artwork(playlist),
            "image_fallback_url": TidalBackend.catalog_artwork({"image_url": playlist.get("image_fallback_url")})
            or TidalBackend.catalog_artwork(playlist, playlist_wide=True),
        }
    creator = getattr(playlist, "creator", None)
    return {
        "id": getattr(playlist, "id", None),
        "name": _safe_str(getattr(playlist, "name", "")),
        "creator": _safe_str(getattr(creator, "name", "") or getattr(creator, "username", "")),
        "image_url": TidalBackend.catalog_artwork(playlist),
        "image_fallback_url": TidalBackend.catalog_artwork(playlist, playlist_wide=True),
    }


def _tidal_search_catalog_row(backend, kind, item):
    if kind == "playlists":
        row = _tidal_search_playlist_row(backend, item)
        row["track_count"] = getattr(item, "num_tracks", None)
        playlist_type = getattr(item, "type", None)
        row["editorial"] = str(getattr(playlist_type, "value", playlist_type) or "").upper() == "EDITORIAL"
        if row["editorial"] and not row["creator"]:
            row["creator"] = "TIDAL"
        return row
    row = {
        "id": getattr(item, "id", None),
        "name": _safe_str(getattr(item, "name", "")),
        "image_url": _safe_artwork(backend, item),
    }
    if kind in ("albums", "tracks"):
        artist = getattr(item, "artist", None)
        row.update(artist=_safe_str(getattr(artist, "name", "")), artist_id=getattr(artist, "id", None))
    if kind == "tracks":
        if getattr(item, "allow_streaming", None) is False:
            row["playable"] = False
        album = getattr(item, "album", None)
        row.update(album=_safe_str(getattr(album, "name", "")), album_id=getattr(album, "id", None),
                   version=_safe_str(getattr(item, "version", "")),
                   artists=_tidal_track_artist_fields(item)["artists"], duration=getattr(item, "duration", 0))
    return row


def _tidal_search_catalog_top_hit(backend, item):
    from tidalapi import Album, Artist, Playlist, Track

    for model, kind in ((Album, "albums"), (Artist, "artists"), (Playlist, "playlists"), (Track, "tracks")):
        if isinstance(item, model):
            row = _tidal_search_catalog_row(backend, kind, item)
            if row["id"] and row["name"]:
                return {"kind": kind, "item": row}
    return None


def _call_with_timeout(fn, timeout_seconds, fallback=None):
    box = {"done": False, "value": fallback, "error": None}

    def _runner():
        try:
            box["value"] = fn()
        except Exception as e:
            box["error"] = e
        finally:
            box["done"] = True

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join(timeout=max(0.1, float(timeout_seconds or 0)))
    if not box["done"]:
        return False, fallback, TimeoutError("operation timed out")
    if box["error"] is not None:
        return False, fallback, box["error"]
    return True, box["value"], None


def _tidal_login_snapshot():
    try:
        backend = APP_INSTANCE.backend if APP_INSTANCE else None
        session = getattr(backend, "session", None)
        return bool(getattr(session, "access_token", None) or getattr(backend, "user", None))
    except Exception:
        return False


def _tidal_status_payload():
    ok, logged_in, error = _call_with_timeout(
        lambda: bool(APP_INSTANCE.backend.check_login()),
        2.0,
        fallback=_tidal_login_snapshot(),
    )
    if not ok:
        logger.warning("TIDAL status unavailable: %s", error)
        return {
            "logged_in": bool(logged_in),
            "tidal_username": "",
            "tidal_library_account": _tidal_library_account_marker() if logged_in else "",
            "tidal_online": False,
            "offline": True,
            "error": "TIDAL is unavailable.",
        }
    return {
        "logged_in": bool(logged_in),
        "tidal_username": _tidal_account_display_name() if logged_in else "",
        "tidal_library_account": _tidal_library_account_marker() if logged_in else "",
        "tidal_online": True,
        "offline": False,
    }


def _probe_external_online(timeout=_ONLINE_STATE_TCP_TIMEOUT):
    last_error = ""
    for host, port in _ONLINE_STATE_TCP_TARGETS:
        target = f"{host}:{port}"
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return {
                    "online": True,
                    "target": target,
                    "confidence": "confirmed",
                    "error": "",
                }
        except Exception as e:
            last_error = str(e or "").strip()
            continue
    return {
        "online": False,
        "target": ",".join(f"{host}:{port}" for host, port in _ONLINE_STATE_TCP_TARGETS),
        "confidence": "all_failed",
        "error": last_error or "all internet checks failed",
    }


def _schedule_active_tidal_offline_stop():
    """Clear an active TIDAL stream that still depends on network playback."""
    def network_backed_track(player):
        context = _status_playback_context(player)
        track_id = context.get("current_track_id")
        if (
            str(context.get("source") or "").lower() == "tidal"
            and context.get("playback_state") == "playing"
            and context.get("current_track_valid")
            and not _tidal_ram.protects_playback_from_offline_probe(track_id)
        ):
            return track_id
        return None

    try:
        player = APP_INSTANCE.player if APP_INSTANCE is not None else None
        track_id = network_backed_track(player)
        if track_id is None:
            return False

        def stop_if_current():
            if (APP_INSTANCE is not None and APP_INSTANCE.player is player
                    and network_backed_track(player) == track_id):
                return _finalize_end_of_queue_playback("TIDAL playback stopped: network unavailable")
            return False

        logger.info(
            "Confirmed network loss while TIDAL is playing; "
            "scheduling stopped playback state"
        )
        GLib.idle_add(stop_if_current)
        return True
    except Exception as e:
        logger.debug(
            "TIDAL offline playback-state cleanup skipped: %s",
            e,
        )
        return False


def _online_state_payload(force=False):
    now = time.time()
    with _ONLINE_STATE_LOCK:
        cached = dict(_ONLINE_STATE)
    if not force and now - float(cached.get("checked_at", 0) or 0) < _ONLINE_STATE_TTL:
        return {
            "online": bool(cached.get("online")),
            "checked_at": cached.get("checked_at", 0),
            "method": cached.get("method", "tcp_connect"),
            "target": cached.get("target", ""),
            "confidence": cached.get("confidence", "unknown"),
            "error": cached.get("error", ""),
        }
    try:
        result = _probe_external_online()
        payload = {
            "online": bool(result.get("online")),
            "checked_at": time.time(),
            "method": "tcp_connect",
            "target": result.get("target", ""),
            "confidence": result.get("confidence", "unknown"),
            "error": result.get("error", ""),
        }
    except Exception as e:
        payload = {
            "online": True,
            "checked_at": time.time(),
            "method": "tcp_connect",
            "target": "",
            "confidence": "unknown",
            "error": str(e or "").strip(),
        }
    with _ONLINE_STATE_LOCK:
        transitioned_offline = (
            bool(_ONLINE_STATE.get("online"))
            and not bool(payload.get("online"))
        )
        _ONLINE_STATE.update(payload)
    if transitioned_offline:
        _schedule_active_tidal_offline_stop()
    return payload


def _mark_online_unavailable(error=""):
    logger.debug("online source unavailable without changing generic online state: %s", error)


def _offline_online_source_payload():
    return {
        "ok": False,
        "offline": True,
        "error": "You are offline.",
    }


class ControlHandler(BaseHTTPRequestHandler):

    def _send_playback_event(self, cursor):
        payload = json.dumps(cursor, separators=(",", ":")).encode()
        self.wfile.write(b"event: cursor\ndata: " + payload + b"\n\n")
        self.wfile.flush()

    def _serve_playback_events(self):
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "").lower()
        if (
            self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")
            or (origin and origin.lower() not in (f"http://{host}", f"https://{host}"))
        ):
            self.send_error(403)
            return
        fanout = _playback_status_events
        subscriber = fanout.subscribe()
        if subscriber is None:
            self.send_error(503)
            return
        subscription, inbox, ready = subscriber
        watch_dac = parse_qs(urlparse(self.path).query).get("dac") == ["1"]
        watching = False
        try:
            # Limit an actual write to a stalled client. The idle wait below
            # has no timeout and need not write to notice a TCP close.
            self.connection.settimeout(5)
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if watch_dac:
                _refresh_dac_observer(repair=True)
                _dac_availability_watch.subscribe()
                watching = True
                ready["dac_availability_watch"] = True
                cursor = fanout.sample()
                ready["dac_availability"] = (
                    _cached_dac_availability(cursor)
                    if (cursor.epoch, cursor.seq) == (ready["epoch"], ready["seq"]) else None
                )
            self._send_playback_event(ready)
            while True:
                try:
                    readable, _, _ = select((self.connection, inbox.reader), (), ())
                except ValueError:
                    # A failed wake socket may have been retired by the publisher.
                    return
                # This request is a one-way stream. A readable client socket
                # signals closure, or bytes that this stream does not accept.
                if self.connection in readable:
                    return
                change = inbox.pop()
                if change is None:
                    return
                self._send_playback_event(change)
        except OSError:
            # Clients disconnect on navigation, suspend or loss of connectivity.
            pass
        finally:
            fanout.unsubscribe(subscription)
            if watching:
                _dac_availability_watch.unsubscribe()

    def log_message(self, format, *args):
        # The HTTP parser can send an error before assigning a request path.
        request_path = getattr(self, "path", None)
        if not request_path:
            return
        # Suppress rejected callback and credential-bearing request lines.
        try:
            path = urlparse(request_path).path
            if path.startswith(("/api/spotify/", "/qobuz/", "/scrobble/")):
                return
        except ValueError:
            return
        msg = format % args
        if ('"/status ' in msg or '"/tidal/play/' in msg or '"/tidal/login/poll' in msg):
            return
        logger.info("HTTP %s - %s", self.address_string(), msg)

    def _send_json(self, data, no_store=False, *, status=200, queue_sample=None, headers=None):
        path = self.path.split("?", 1)[0]
        if (getattr(APP_INSTANCE, "session_host", None) is None
                and path in ("/status", "/session") and self.path != maintenance_pause.STATUS_PATH
                and isinstance(data, dict)):
            _tidal_memory_update_status(path, data, queue_sample)
            request = queue_sample[0] if queue_sample is not None and data.get("tidal_memory_pending") else None
            track_id = data.get("current_track_id" if path == "/status" else "track_id")
            data["playback_target"] = (
                _tidal_playback_target(track_id, request)
                if track_id and data.get("source") == "tidal" and data.get("current_track_valid")
                else None
            )
        cursor = getattr(self, "_playback_response_cursor", None)
        if path == "/status" and status == 200 and cursor and isinstance(data, dict):
            data["dac_availability"] = _status_dac_availability(data, cursor)
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(body)))
        if cursor is not None:
            for name, value in cursor.headers().items():
                self.send_header(name, value)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if no_store or cursor is not None:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(body)

    def _send_playback_change(self, data, reason):
        if data.get("result") != "superseded":
            _publish_tidal_playback_change(reason)
        self._send_json(data)

    def _handle_remote_transport(self):
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "").lower()
        if (
            self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none")
            or (origin and origin.lower() not in (f"http://{host}", f"https://{host}"))
        ):
            self.send_error(403)
            return
        handlers = {
            "pause": _tidal_pause_payload, "resume": _tidal_resume_payload,
            "next": _tidal_next_payload, "prev": _tidal_prev_payload,
        }
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024 or self.headers.get("Transfer-Encoding"):
                raise ValueError("bad transport body length")
            if self.headers.get_content_type() != "application/json":
                raise ValueError("expected JSON")
            self.connection.settimeout(5)
            data = json.loads(self.rfile.read(length))
            action = data["action"]
            target = data["expected_target"]
            if not isinstance(action, str) or action not in (*handlers, "seek"):
                raise ValueError("unknown action")
            if not isinstance(target, str) or not 0 < len(target) <= 256:
                raise ValueError("missing playback target")
            position = data.get("position")
            if action == "seek" and (
                type(position) not in (int, float) or not isfinite(position) or position < 0
            ):
                raise ValueError("invalid seek position")
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            self._send_json({"ok": False, "error": "invalid_transport_request"}, no_store=True, status=400)
            return

        with _remote_transport_lock:
            if _current_playback_target() != target:
                result = _playback_target_changed()
            elif action == "seek":
                result = _tidal_seek_payload(
                    position, lambda cursor: setattr(self, "_playback_response_cursor", cursor),
                    expected_target=target,
                )
            else:
                result = handlers[action](target) if action in ("next", "prev") else handlers[action]()
                if not result.get("accepted_target") and not result.get("error") and result.get("result") != "superseded":
                    self._playback_response_cursor = _publish_tidal_playback_change(
                        "navigation" if action in ("next", "prev") else action,
                    )
            if not getattr(self, "_playback_response_cursor", None):
                self._playback_response_cursor = _playback_status_events.sample()
            current = _current_playback_target()
            accepted_target = result.get("accepted_target")
            if action in ("seek", "resume") and accepted_target and current != accepted_target:
                result = _playback_target_changed()
            pending = _tidal_ram.preparation
            if (pending is not None and action != "seek" and not result.get("error")
                    and current == _tidal_playback_target(pending.track_id, pending)):
                result["playback"] = _tidal_preparing_snapshot(pending)
        reply = {**result, "playback_target": current}
        reply["ok"] = bool(result.get("ok", not result.get("error") and result.get("result") != "superseded"))
        status = 409 if result.get("error") == "playback_target_changed" else 200
        self._send_json(reply, no_store=True, status=status)

    def _reject_retired_route(self, *, read_only=False):
        path = urlparse(self.path).path.rstrip("/")
        locked_settings = ("/api/settings/provider-radio", "/api/settings/playlist-maintenance")
        if ((not read_only and path in locked_settings)
                or any(path == route or path.startswith(route + "/") for route in _RETIRED_HTTP_ROUTES)):
            self.send_error(404)
            return True
        service = getattr(APP_INSTANCE, "session_host", None)
        if service is not None:
            link = getattr(APP_INSTANCE, "session_link", None)
            if link is not None and self.command == "POST" and path.startswith("/api/settings/tidal-login/"):
                import session_service
                return session_service.login_request(link, self)
            return service.handle(self)
        if path == "/api/local/test-play":
            self.send_error(404)
            return True
        if path == "/tidal/queue/restore":
            self._send_json({"ok": False, "error": "restore_unavailable"}, status=404, no_store=True)
            return True
        return False

    def do_GET(self):

        global APP_INSTANCE, PLAY_QUEUE, QUEUE_INDEX, CURRENT_STREAM_INFO
        global REPEAT_MODE, SHUFFLE_ON, ORIGINAL_QUEUE, PLAY_QUEUE_META_CACHE
        global _OAUTH_FUTURE

        if self._reject_retired_route(read_only=True):
            return
        # Pass the same live state as session_service.bootstrap, even when launched as __main__.
        main = sys.modules[__name__]
        static_path = urlparse(self.path).path
        if self.path == "/api/system/usb-urb":
            return headless_settings.usb_status(self, main)
        if static_path == "/api/playback/events":
            return self._serve_playback_events()
        if static_path in ("/tidal/explore/categories", "/tidal/explore/category", "/tidal/explore/playlists"):
            return headless_shelves.explore(self, main, static_path)
        # Stamp a lower bound before any mutable state is sampled. A publish
        # concurrent with this read requests another snapshot at its revision.
        self._playback_response_cursor = (
            _playback_status_events.sample() if static_path in ("/status", "/session") else None
        )
        # Sessions handle these redirects too. Keep direct requests consistent
        # while the headless service is starting or shutting down.
        if static_path == "/" or static_path.startswith("/ui_web/"):
            from session_http import redirect_home, remote_asset, remote_cache

            if redirect_home(self, static_path):
                return
            if not remote_asset(static_path):
                self.send_error(404)
                return
            file_path = os.path.join(_src_dir, static_path.lstrip("/"))
            if os.path.isfile(file_path):
                with open(file_path, "rb") as f:
                    data = f.read()
                try:
                    cache = remote_cache(self.path, data)
                except ValueError:
                    self.send_response(404)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                if cache:
                    self.send_header("Cache-Control", cache)
                if   file_path.endswith(".html"):        mime = "text/html"
                elif file_path.endswith(".css"):         mime = "text/css"
                elif file_path.endswith(".js"):          mime = "application/javascript"
                elif file_path.endswith(".wasm"):        mime = "application/wasm"
                elif file_path.endswith(".webmanifest"): mime = "application/manifest+json"
                elif file_path.endswith(".json"):         mime = "application/json"
                elif file_path.endswith(".png"):         mime = "image/png"
                elif file_path.endswith(".svg"):         mime = "image/svg+xml"
                elif file_path.endswith(".ico"):         mime = "image/x-icon"
                else:                                    mime = "application/octet-stream"
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
            return

        if headless_settings.handle_audio_get(self, main):
            return

        # -- Application release metadata ----------------------------------
        if static_path == "/api/version":
            self._send_json(read_version_payload(), no_store=True)
            return

        if static_path == "/api/update-status":
            self._send_json(read_update_payload(), no_store=True)
            return

        if headless_settings.handle_network_get(self, main, static_path):
            return

        if static_path == "/api/playlists/complete":
            return headless_catalog.complete_playlist(self, main)

        if self.path == maintenance_pause.STATUS_PATH:
            if not maintenance_pause.local_status_request(self.client_address, self.headers, HTTP_PORT):
                self.send_error(404)
                return
            context = _status_playback_context(APP_INSTANCE.player)
            pause = _MAINTENANCE_PAUSE.snapshot(
                str(context.get("current_track_id") or ""),
                paused=context.get("source") == "tidal" and context.get("playback_state") == "paused",
                preparing=_tidal_ram.preparation is not None,
            )
            self._send_json({"maintenance_pause": pause}, no_store=True)
            return

        # -- Status --------------------------------------------------------
        if static_path == "/status":
            player = APP_INSTANCE.player
            (playback_context, raw_position, status_playing, paused_position,
             _started_at, stream_info, queue_sample) = _tidal_memory_status_sample(player)
            audio_state = _audio_output_state()
            bit_perfect_state = _bit_perfect_state(audio_state)
            playback_source = playback_context.get("source")
            current_track_id = playback_context.get("current_track_id")
            context_for_status = playback_context.get("context") or {}
            position = int(_playback_display_position(
                paused_position if playback_context.get("current_track_valid") and not status_playing else raw_position,
                playback_context,
            ))
            status_context_type = context_for_status.get("context_type")
            status_context_id = context_for_status.get("context_id")
            status_context_title = context_for_status.get("context_title")
            if status_context_type == "local":
                status_context_type = None
                status_context_id = None
                status_context_title = None
            status_payload = {
                "running":          True,
                "logged_in":        _tidal_login_snapshot(),
                "tidal_library_account": _tidal_library_account_marker(),
                "sample_rate":      stream_info["sample_rate"],
                "bit_depth":        stream_info["bit_depth"],
                "codec":            stream_info["codec"],
                "playing":          status_playing,
                "playback_state":   playback_context.get("playback_state"),
                "current_track_valid": bool(playback_context.get("current_track_valid")),
                "position":         position,
                "queue_index":      queue_sample[1],
                "queue_length":     queue_sample[2],
                "current_track_id": current_track_id,
                "source":           playback_source,
                "title":            context_for_status.get("title"),
                "artist":           context_for_status.get("artist"),
                "artist_id":        context_for_status.get("artist_id"),
                "artists":          (context_for_status.get("artists") or []) if playback_source == "tidal" else [],
                "album":            context_for_status.get("album"),
                "album_id":         context_for_status.get("album_id"),
                "cover":            context_for_status.get("cover"),
                "duration":         context_for_status.get("duration"),
                "context_type":     status_context_type,
                "context_id":       status_context_id,
                "context_title":    status_context_title,
                "repeat":           REPEAT_MODE,
                "shuffle":          SHUFFLE_ON,
                "exclusive":        bool(getattr(player, "exclusive_lock_mode", False)),
                "output_selected":  audio_state.get("output_selected"),
                "alsa_driver":      audio_state.get("alsa_driver"),
                "alsa_device":      audio_state.get("alsa_device"),
                "dac_name":         audio_state.get("dac_name"),
                "dac_locked":       audio_state.get("dac_locked"),
            }
            status_payload.update(bit_perfect_state)
            self._send_json(status_payload, queue_sample=queue_sample)
            return

        # -- Cache utils ---------------------------------------------------
        if self.path == "/cache/stats":
            self._send_json(cache_stats())
            return

        if self.path == "/cache/clear":
            cache_invalidate()
            logger.info("Cache cleared (all)")
            self._send_json({"cleared": "all"})
            return

        if self.path == "/cache/clear/home":
            cache_invalidate("home")
            cache_invalidate("hires")
            cache_invalidate("featured")
            logger.info("Cache cleared (home)")
            self._send_json({"cleared": "home"})
            return

        if static_path == "/tidal/status":
            self._send_json(_tidal_status_payload(), no_store=True)
            return

        # -- Login: start OAuth flow ---------------------------------------
        # Returns { "url": "...", "user_code": "..." }
        if self.path == "/tidal/login/start":
            with _OAUTH_LOCK:
                try:
                    result       = APP_INSTANCE.backend.start_oauth()
                    _OAUTH_FUTURE = result["future"]
                    logger.info("OAuth started: %s", result["url"])
                    self._send_json({
                        "url":       result["url"],
                        "user_code": result.get("user_code", "")
                    })
                except Exception as e:
                    logger.error("OAuth start failed: %s", e)
                    self._send_json({"error": str(e)})
            return

        # -- Login: poll for completion ------------------------------------
        # Returns { "logged_in": true } or { "logged_in": false, "pending": true }
        if self.path == "/tidal/login/poll":
            with _OAUTH_LOCK:
                future = _OAUTH_FUTURE
            if future is None:
                self._send_json({"logged_in": False, "error": "No login in progress"})
                return
            try:
                if not future.done():
                    self._send_json({"logged_in": False, "pending": True})
                    return
                ok = APP_INSTANCE.backend.finish_login(future)
                if ok:
                    logger.info("OAuth login completed successfully")
                    # Clear all caches so home/playlists reload fresh
                    cache_invalidate()
                    with _OAUTH_LOCK:
                        _OAUTH_FUTURE = None
                    _publish_tidal_playback_change("sign-in")
                    self._send_json({
                        "logged_in": True,
                        "tidal_library_account": _tidal_library_account_marker(),
                    })
                else:
                    err = APP_INSTANCE.backend.get_last_login_error()
                    self._send_json({"logged_in": False, "error": err})
            except Exception as e:
                logger.error("OAuth poll failed: %s", e)
                self._send_json({"logged_in": False, "error": str(e)})
            return

        # -- Logout --------------------------------------------------------
        if self.path == "/tidal/logout":
            try:
                APP_INSTANCE.backend.logout()
                cache_invalidate()
                logger.info("Logged out and cache cleared")
                _publish_tidal_playback_change("sign-out")
                self._send_json({"logged_out": True, "tidal_library_account": ""})
            except Exception as e:
                logger.error("Logout failed: %s", e)
                self._send_json({"error": str(e)})
            return

        if headless_shelves.handle_get(self, main, static_path):
            return
        if self.path == "/tidal/playlists/find_duplicates":
            return headless_playlists.find_duplicates(self, main)
        if static_path == "/now-playing-albums":
            self._send_json(
                _resolve_now_playing_album_destinations(),
                no_store=True,
            )
            return

        if static_path == "/tidal/now-playing-album":
            self._send_json(_resolve_now_playing_tidal_album(), no_store=True)
            return

        if self.path.startswith("/tidal/search"):
            return headless_search.search(self, main)
        if headless_catalog.handle_get(self, main):
            return

        # -- Queue: read state ---------------------------------------------
        if self.path == "/tidal/queue":
            with _QUEUE_LOCK:
                tracks = []
                for tid in PLAY_QUEUE:
                    meta = PLAY_QUEUE_META_CACHE.get(str(tid))
                    if not meta:
                        meta = {"id": tid, "title": "", "artist": "",
                                "cover": "", "duration": 0, "quality": ""}
                    tracks.append(meta)
                payload = {
                    "queue_index":  QUEUE_INDEX,
                    "queue_length": len(PLAY_QUEUE),
                    "queue_version": _queue_order_version_locked(),
                    "tracks":       tracks
                }
            self._send_json(payload, no_store=True)
            return

        # -- Queue: jump to index ------------------------------------------
        if self.path.startswith("/tidal/queue/jump/"):
            arrived_at = time.monotonic()
            try:
                idx = int(self.path.split("/")[-1])
            except ValueError:
                self.send_error(400)
                return
            try:
                _require_audio_output_for_playback("queue jump")
            except AudioOutputUnavailable as e:
                self._send_json(e.to_payload())
                return
            proof = self.headers.get("X-Srova-Queue-Snapshot")
            if self.headers.get("X-Srova-Next-Remote") == "1":
                reply, status = _queue_jump_payload(idx, arrived_at, proof, next_remote=True)
            else:
                reply, status = _queue_jump_payload(idx, arrived_at, proof)
            self._send_json(reply, status=status, no_store=True)
            return

        # -- Queue: remove track at index ----------------------------------
        if self.path.startswith("/tidal/queue/remove/"):
            try:
                idx = int(self.path.split("/")[-1])
            except ValueError:
                self.send_error(400)
                return
            removed_current = False
            snapshot = self.headers.get("X-Srova-Queue-Snapshot")
            with _tidal_ram.navigation_lock:
                with _QUEUE_LOCK:
                    stale = snapshot is not None and snapshot != f"{QUEUE_INDEX}:{_queue_order_version_locked()}"
                    if not stale:
                        _queue_ensure_canonical_locked()
                        if 0 <= idx < len(PLAY_QUEUE):
                            removed_current = _queue_remove_active_index_locked(idx)
                if removed_current:
                    _finalize_end_of_queue_playback("Current queue item removed")
            if stale:
                self._send_json({
                    "ok": False,
                    "queue_changed": True,
                    "error": "The Play Queue changed. Select the track again.",
                }, status=409, no_store=True)
                return
            save_queue()
            self._send_json({
                "result": "ok",
                "queue_length": len(PLAY_QUEUE),
                "stopped": removed_current,
            })
            return

        # -- Queue: clear upcoming -----------------------------------------
        if self.path == "/tidal/queue/clear/upcoming":
            with _tidal_ram.navigation_lock, _QUEUE_LOCK:
                _queue_ensure_canonical_locked()
                if QUEUE_INDEX < len(PLAY_QUEUE):
                    _queue_remove_active_indices_locked(range(QUEUE_INDEX + 1, len(PLAY_QUEUE)))
            save_queue()
            self._send_json({"result": "ok", "queue_length": len(PLAY_QUEUE)})
            return

        # -- Queue: clear all and stop -------------------------------------
        if self.path == "/tidal/queue/clear":
            _invalidate_tidal_stream_resolution("queue-clear")
            _disarm_queue_auto_advance("queue-clear")
            try:
                APP_INSTANCE.player.stop()
                _schedule_idle_release(1)
            except Exception:
                pass
            _reset_idle_playback_context()
            with _QUEUE_LOCK:
                PLAY_QUEUE.clear()
                ORIGINAL_QUEUE.clear()
                PLAY_QUEUE_META_CACHE.clear()
                QUEUE_INDEX = 0
            save_queue()
            self._send_json({"result": "ok"})
            return

        # -- DAC: manual force-release -----------------------------------------
        # Stops playback immediately and releases the hw:0,0 exclusive handle
        # so Audirvana / Squeezelite can take over. Use as a failsafe when the
        # automatic idle-release does not fire (especially on Pi 5 with alsa_mmap).
        if self.path == "/tidal/dac/release":
            _tidal_memory_save_output_position("manual DAC release")
            _invalidate_tidal_stream_resolution("dac-release")
            _disarm_queue_auto_advance("dac-release")
            try:
                APP_INSTANCE.player.stop()
            except Exception as e:
                logger.debug("DAC release: player.stop() error: %s", e)
            # Immediately clear exclusive-mode flags then park on ALSA default.
            # Mirrors _schedule_idle_release() but fires right now with no delay.
            try:
                player = APP_INSTANCE.player
                player.exclusive_lock_mode = False
                player.bit_perfect_mode    = False
                player.active_rate_switch  = False
                def _do_release_now():
                    try:
                        release_driver = "ALSA" if ALSA_DRIVER == "alsa_mmap" else ALSA_DRIVER
                        player.set_output(release_driver, "default")
                        logger.info("DAC force-released by user")
                    except Exception as e:
                        logger.warning("DAC force-release set_output failed: %s", e)
                    return False
                GLib.idle_add(_do_release_now)
            except Exception as e:
                logger.warning("DAC force-release failed: %s", e)
                self._send_json({"error": str(e)})
                return
            _cancel_idle_release()
            # GLib performs the output switch asynchronously.
            # This response confirms scheduling, not PCM release.
            self._send_playback_change({
                "result": "released",
                "completion": "scheduled",
            }, "output-release")
            return

        # -- DAC: manual exclusive-mode grab -----------------------------------
        # Re-runs configure_audio() to claim hw:0,0 in bit-perfect exclusive mode.
        # Use on Pi 5 cold boot when the automatic ALSA probe did not result in a
        # working bit-perfect output. Does NOT start playback -- press Play after.
        if self.path == "/tidal/dac/exclusive":
            if not _native_audio_allowed(
                "output_claim",
                source="manual-exclusive",
            ):
                error = AudioOutputUnavailable(
                    _NATIVE_PLAYBACK_BLOCKED,
                    error_code=_NATIVE_PLAYBACK_BLOCKED,
                )
                self._send_json(error.to_payload(), no_store=True)
                return
            _cancel_idle_release()
            def _grab():
                configure_audio()
                return False
            GLib.idle_add(_grab)
            logger.info("DAC exclusive mode requested by user")
            # A second ownership check and the actual output claim
            # occur later in the GLib callback. Neither is yet verified.
            self._send_json({
                "result": "ok",
                "completion": "scheduled",
            })
            return

        if self.path.startswith("/tidal/play/"):
            arrived_at = time.monotonic()
            track_id = str(self.path.split("/")[-1])
            self._send_json(_direct_tidal_selection(track_id, arrived_at), no_store=True)
            return

        # -- Session state (for multi-device sync) ------------------------
        if static_path == "/session":
            player = APP_INSTANCE.player
            (playback_context, raw_position, session_playing, paused_position,
             started_at, stream_info, queue_sample) = _tidal_memory_status_sample(player)
            context_for_session = playback_context.get("context") or {}

            # Calculate position from wall-clock time -- reliable across sleep/wake
            position = 0
            try:
                if session_playing and playback_context.get("current_track_valid"):
                    raw_session_position = int(time.time() - started_at) if started_at else raw_position
                    position = int(_playback_display_position(raw_session_position, playback_context))
                elif playback_context.get("current_track_valid"):
                    position = int(_playback_display_position(
                        paused_position,
                        playback_context,
                    ))
            except Exception:
                position = 0
            self._send_json({
                "playing":       session_playing,
                "logged_in": _tidal_login_snapshot(),
                "tidal_library_account": _tidal_library_account_marker(),
                "playback_state": playback_context.get("playback_state"),
                "current_track_valid": bool(playback_context.get("current_track_valid")),
                "position":      position,
                "track_id":      playback_context.get("current_track_id"),
                "source":        playback_context.get("source"),
                "title":         context_for_session.get("title"),
                "artist":        context_for_session.get("artist"),
                "artist_id":     context_for_session.get("artist_id"),
                "artists":       (context_for_session.get("artists") or []) if playback_context.get("source") == "tidal" else [],
                "album":         context_for_session.get("album"),
                "album_id":      context_for_session.get("album_id"),
                "cover":         context_for_session.get("cover"),
                "duration":      context_for_session.get("duration", 0),
                "context_title": context_for_session.get("context_title"),
                "context_type":  context_for_session.get("context_type"),
                "context_id":    context_for_session.get("context_id"),
                "queue_length":  queue_sample[2],
                "queue_index":   queue_sample[1],
                "repeat":        REPEAT_MODE,
                "shuffle":       SHUFFLE_ON,
                "sample_rate":   stream_info["sample_rate"],
                "bit_depth":     stream_info["bit_depth"],
                "codec":         stream_info["codec"],
            }, queue_sample=queue_sample)
            return

        # -- Playback controls ---------------------------------------------
        if self.path == "/tidal/pause":
            self._send_playback_change(_tidal_pause_payload(), "pause")
            return

        if self.path == "/tidal/resume":
            self._send_playback_change(_tidal_resume_payload(), "resume")
            return

        if self.path == "/tidal/next":
            self._send_playback_change(_tidal_next_payload(), "navigation")
            return

        if self.path == "/tidal/prev":
            self._send_playback_change(_tidal_prev_payload(), "navigation")
            return

        if self.path == "/tidal/repeat":
            with _QUEUE_LOCK:
                REPEAT_MODE = {"off": "all", "all": "one"}.get(REPEAT_MODE, "off")
                repeat = REPEAT_MODE
                self._playback_response_cursor = _publish_tidal_playback_change("repeat", repeat=repeat)
            logger.info("Repeat mode: %s", repeat)
            save_queue(notify=False)
            self._send_json({"repeat": repeat})
            return

        if self.path == "/tidal/shuffle":
            with _tidal_ram.navigation_lock:
                try:
                    shuffle_active_playback = bool(APP_INSTANCE.player.is_playing())
                except Exception:
                    shuffle_active_playback = False
                with _TIDAL_EOS_WATCHDOG_LOCK, _QUEUE_LOCK:
                    previous = (_active_queue_auto_advance_snapshot_locked()
                                if shuffle_active_playback and _TIDAL_EOS_WATCHDOG is not None else None)
                    identity = _queue_current_identity_locked()
                    SHUFFLE_ON = not SHUFFLE_ON
                    logger.info("Shuffle: %s", SHUFFLE_ON)
                    if SHUFFLE_ON:
                        if shuffle_active_playback:
                            _queue_shuffle_future_after_current_locked(identity)
                        else:
                            _queue_shuffle_from_canonical_locked(identity)
                    else:
                        _queue_restore_canonical_locked(
                            identity,
                            keep_current_boundary=shuffle_active_playback,
                        )
                    if previous is not None:
                        _rebase_tidal_eos_watchdog_after_shuffle(previous)
            save_queue()
            self._send_json({
                "shuffle": SHUFFLE_ON,
                "queue_index": QUEUE_INDEX,
                "queue_length": len(PLAY_QUEUE),
                "active_playback": shuffle_active_playback,
            })
            return

        if self.path.startswith("/tidal/seek/"):
            pos_str = self.path.split("/")[-1]
            try:
                position = float(pos_str)
                self._send_json(_tidal_seek_payload(
                    position, lambda cursor: setattr(self, "_playback_response_cursor", cursor),
                ))
            except Exception as e:
                logger.warning("Seek failed: %s", e)
                self._send_json({"ok": False, "error": str(e)})
            return

        if headless_catalog.handle_favorites(self, main):
            return
        if static_path.startswith("/tidal/lyrics/"):
            return headless_catalog.lyrics(self, main, static_path)
        if headless_settings.handle_get(self, main, static_path):
            return

        self.send_error(404)


    def do_POST(self):

        global APP_INSTANCE, PLAY_QUEUE, QUEUE_INDEX, ORIGINAL_QUEUE
        global SHUFFLE_ON, PLAY_QUEUE_META_CACHE

        if self._reject_retired_route():
            return
        main = sys.modules[__name__]
        if headless_settings.handle_guarded_post(self, main):
            return
        if self.path == "/api/playback/transport":
            return self._handle_remote_transport()
        if self.path == "/tidal/queue/clear-preserving-current":
            if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
                self.send_error(400)
                return
            self._send_json(_clear_queue_preserving_current(), no_store=True)
            return
        if self.path == "/__local/tidal-network-restored":
            if self.client_address[0] not in ("127.0.0.1", "::1") or self.headers.get("Origin"):
                self.send_error(404)
                return
            if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
                self.send_error(400)
                return
            scheduled = _tidal_ram.network_restored(GLib.idle_add)
            self._send_json({"ok": True, "retry_scheduled": scheduled}, no_store=True)
            return
        # -- Playback controls, POST-compatible for clients using commands ---
        if self.path == "/tidal/pause":
            self._send_playback_change(_tidal_pause_payload(), "pause")
            return

        if self.path == "/tidal/resume":
            self._send_playback_change(_tidal_resume_payload(), "resume")
            return

        if self.path == "/tidal/next":
            self._send_playback_change(_tidal_next_payload(), "navigation")
            return

        if self.path == "/tidal/prev":
            self._send_playback_change(_tidal_prev_payload(), "navigation")
            return

        length = int(self.headers.get("Content-Length", 0))
        try:
            body    = self.rfile.read(length)
            payload = json.loads(body)
        except Exception:
            self.send_error(400)
            return

        if self.path in ("/api/settings/tidal-storage", "/api/settings/tidal-storage/preview"):
            return headless_settings.storage_update(self, main, payload)

        # -- Queue: reorder one upcoming track -----------------------------
        if self.path == "/tidal/queue/reorder":
            global _QUEUE_REORDER_REVISION
            try:
                from_index = int(payload.get("from_index"))
                to_index = int(payload.get("to_index"))
            except (TypeError, ValueError):
                self.send_error(400)
                return
            expected = payload.get("expected_queue_version")
            change = None
            stale = False
            try:
                with _tidal_ram.navigation_lock, _QUEUE_LOCK:
                    previous_version = _queue_order_version_locked()
                    stale = "expected_queue_version" in payload and expected != previous_version
                    if not stale:
                        request = _tidal_ram.preparation
                        pending_index = _tidal_memory_target_index_locked(request) if request else -1
                        active_before = _tidal_memory_reorder_window_locked(QUEUE_INDEX)
                        pending_before = _tidal_memory_reorder_window_locked(pending_index)
                        if from_index != to_index:
                            _queue_ensure_canonical_locked()
                        if _queue_move_upcoming_index_locked(from_index, to_index):
                            _QUEUE_REORDER_REVISION += 1
                            next_pending = _queue_index_after_move(pending_index, from_index, to_index)
                            if request is _tidal_ram.preparation and pending_index >= 0:
                                request.index = next_pending
                            update_prefetch = active_before != _tidal_memory_reorder_window_locked(QUEUE_INDEX)
                            reconcile_preparation = pending_before != _tidal_memory_reorder_window_locked(next_pending)
                            change = {
                                "from_index": from_index,
                                "to_index": to_index,
                                "queue_index": QUEUE_INDEX,
                                "queue_length": len(PLAY_QUEUE),
                                "previous_version": previous_version,
                                "queue_version": _queue_order_version_locked(),
                            }
                            _publish_tidal_playback_change("queue-reorder", queue_reorder=change)
                        reply = {
                            "ok": True,
                            "from_index": from_index,
                            "to_index": to_index,
                            "queue_index": QUEUE_INDEX,
                            "queue_length": len(PLAY_QUEUE),
                            "queue_reorder": change,
                        }
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)})
                return
            if stale:
                self._send_json({"ok": False, "error": "Queue changed. Try the move again."}, status=409, no_store=True)
                return
            if change is not None:
                save_queue(notify=False, update_prefetch=update_prefetch, reconcile_preparation=reconcile_preparation)
            self._send_json(reply, no_store=True)
            return

        # -- Network / Remote Access and audio output preferences ----------
        if headless_settings.handle_post(self, main, payload):
            return

        # -- Queue: replace entirely and start playback --------------------
        # Shuffle from a native collection submits the full list in source order.
        if self.path == "/tidal/queue/replace":
            if self.headers.get("X-Srova-Next-Remote") == "1":
                result, status = _next_replace(payload, self.headers.get("X-Srova-Queue-Snapshot"))
                self._send_json(result, status=status, no_store=True)
                return
            tracks = payload.get("tracks", [])
            if not _tidal_queue_rows(tracks):
                self._send_json({"ok": False, "error": "invalid_selection"}, status=400, no_store=True)
                return
            shuffle = payload.get("shuffle", False)
            preserve_manual = payload.get("preserve_manual", False)
            ctx_type = str(payload.get("context_type") or "").strip()
            ctx_id = str(payload.get("context_id") or "").strip()
            ctx_title = str(payload.get("context_title") or "").strip()
            selected_index = payload.get("start_index", 0)
            if not isinstance(preserve_manual, bool) or (preserve_manual and (
                ctx_type != "mysongs" or shuffle is not False
                or type(selected_index) is not int
                or not 0 <= selected_index < len(tracks)
                or any(not _TIDAL_NATIVE_TRACK_ID.fullmatch(str(track["id"]).strip()) for track in tracks)
            )):
                self._send_json(
                    {"ok": False, "error": "Choose a track from Favorite tracks."},
                    status=400, no_store=True,
                )
                return
            if not isinstance(shuffle, bool) or (shuffle and (
                ctx_type not in ("album", "playlist")
                or not ctx_id or not tracks
                or any(not _TIDAL_NATIVE_TRACK_ID.fullmatch(str(track["id"]).strip()) for track in tracks)
            )):
                self._send_json(
                    {"ok": False, "error": "Shuffle needs a TIDAL album or playlist with tracks."},
                    status=400, no_store=True,
                )
                return

            cached = None
            if len(tracks) == 1:
                selected = tracks[0]
                cached = _tidal_cached_prepared_selection(str(selected.get("id") or "").strip(), selected)
            if cached is None:
                if (payload.get("prepared_only") is True
                        or not _online_state_payload(force=True).get("online")):
                    self._send_json(_offline_online_source_payload(), no_store=True)
                    return
            if tracks:
                try:
                    _require_audio_output_for_playback("queue replace playback")
                except AudioOutputUnavailable as e:
                    self._send_json(e.to_payload())
                    return
            start_idx = 0 if shuffle else int(selected_index)

            with _tidal_ram.navigation_lock:
                previous_preparation = _tidal_ram.preparation if preserve_manual else None
                _invalidate_tidal_stream_resolution("queue-replace")
                with _QUEUE_LOCK:
                    manual = []
                    manual_meta = {}
                    if preserve_manual:
                        first_upcoming = QUEUE_INDEX + 1
                        if (QUEUE_INDEX == 0 and PLAY_QUEUE
                                and str(CURRENT_CONTEXT.get("track_id") or "") != PLAY_QUEUE[0]
                                and (previous_preparation is None
                                     or _tidal_memory_target_index_locked(previous_preparation) != 0)):
                            # In an idle, initially empty queue, the first manual
                            # insert uses slot zero before anything has played.
                            first_upcoming = 0
                        manual = [track for track in PLAY_QUEUE[first_upcoming:] if isinstance(track, _ManualQueueTrack)]
                        manual_meta = {
                            track: PLAY_QUEUE_META_CACHE[track] for track in manual if track in PLAY_QUEUE_META_CACHE
                        }
                    PLAY_QUEUE.clear()
                    ORIGINAL_QUEUE.clear()
                    PLAY_QUEUE_META_CACHE.clear()
                    for t in tracks:
                        tid = str(t.get("id", "")).strip()
                        if tid:
                            PLAY_QUEUE.append(tid)
                            PLAY_QUEUE_META_CACHE[tid] = t
                    if manual:
                        PLAY_QUEUE[start_idx + 1:start_idx + 1] = manual
                        for tid, meta in manual_meta.items():
                            PLAY_QUEUE_META_CACHE.setdefault(tid, meta)
                    ORIGINAL_QUEUE.extend(PLAY_QUEUE)
                    if PLAY_QUEUE:
                        if shuffle:
                            SHUFFLE_ON = True
                            _queue_shuffle_from_canonical_locked()
                        else:
                            QUEUE_INDEX = max(0, min(start_idx, len(PLAY_QUEUE) - 1))
                            if SHUFFLE_ON:
                                _queue_shuffle_future_after_current_locked(_queue_current_identity_locked(), len(manual))
                    else:
                        QUEUE_INDEX = 0
                    if ctx_type:
                        CURRENT_CONTEXT["context_type"] = ctx_type
                        CURRENT_CONTEXT["context_id"] = ctx_id or None
                        CURRENT_CONTEXT["context_title"] = ctx_title or None
                    idx = QUEUE_INDEX
                    queue_length = len(PLAY_QUEUE)
                    if preserve_manual:
                        _QUEUE_REORDER_REVISION += 1
                        selected_id = PLAY_QUEUE[idx]
                save_queue()
                if preserve_manual or cached is not None:
                    track_id = selected_id if preserve_manual else cached.audio.selection[0]
                    supports_prepared = callable(getattr(getattr(APP_INSTANCE, "player", None), "set_prepared_output_config", None))
                    request = _tidal_ram.begin_preparation(
                        idx, track_id, defer_queue_index=cached is not None or supports_prepared, cached_prepared=cached,
                    )
                    _tidal_memory_schedule_play(request)
                else:
                    GLib.idle_add(lambda: play_queue_index(idx))
            reply = {"result": "ok", "queue_length": queue_length}
            if shuffle:
                reply["shuffle"] = True
            self._send_json(reply)
            return

        # -- Queue: append tracks to end -----------------------------------
        # Body: {tracks: [{id,title,artist,cover,duration,quality},...]}
        if self.path == "/tidal/queue/append":
            tracks = payload.get("tracks", [])
            if not _tidal_queue_rows(tracks):
                self._send_json({"ok": False, "error": "invalid_selection"}, status=400, no_store=True)
                return
            if not _online_state_payload(force=True).get("online"):
                self._send_json(_offline_online_source_payload(), no_store=True)
                return
            with _QUEUE_LOCK:
                _queue_ensure_canonical_locked()
                for t in tracks:
                    tid = str(t.get("id", "")).strip()
                    if tid:
                        tid = _ManualQueueTrack(tid)
                        PLAY_QUEUE.append(tid)
                        ORIGINAL_QUEUE.append(tid)
                        PLAY_QUEUE_META_CACHE[tid] = t
            save_queue()
            self._send_json({"result": "ok", "queue_length": len(PLAY_QUEUE)})
            return

        # -- Queue: insert tracks immediately after current track -----------
        # Body: {tracks: [{id,title,artist,cover,duration,quality},...]}
        if self.path == "/tidal/queue/insert_next":
            tracks = payload.get("tracks", [])
            if not _tidal_queue_rows(tracks):
                self._send_json({"ok": False, "error": "invalid_selection"}, status=400, no_store=True)
                return
            if not _online_state_payload(force=True).get("online"):
                self._send_json(_offline_online_source_payload(), no_store=True)
                return
            with _tidal_ram.navigation_lock, _QUEUE_LOCK:
                _queue_ensure_canonical_locked()
                identity = _queue_current_identity_locked()
                insert_at = QUEUE_INDEX + 1
                original_insert_at = len(ORIGINAL_QUEUE)
                if ORIGINAL_QUEUE and identity:
                    original_insert_at = _queue_find_identity_index_locked(ORIGINAL_QUEUE, identity) + 1
                for i, t in enumerate(tracks):
                    tid = str(t.get("id", "")).strip()
                    if tid:
                        tid = _ManualQueueTrack(tid)
                        pending = _tidal_ram.preparation
                        if pending and pending.index >= insert_at + i:
                            pending.index += 1
                        PLAY_QUEUE.insert(insert_at + i, tid)
                        ORIGINAL_QUEUE.insert(original_insert_at + i, tid)
                        PLAY_QUEUE_META_CACHE[tid] = t
            save_queue()
            self._send_json({"result": "ok", "queue_length": len(PLAY_QUEUE)})
            return

        if headless_playlists.handle_post(self, main, payload):
            return

        self.send_error(404)

    def do_PUT(self):
        if self._reject_retired_route():
            return
        self.send_error(404)


    def do_DELETE(self):

        if self._reject_retired_route():
            return
        self.send_error(404)


def _probe_alsa_device():
    """Return True if the ALSA device is fully enumerated and ready to open.

    Strategy 1: aplay -l -- lists all ALSA devices. If the target card/device
    appears in the output the kernel driver has attached and the device is usable.
    This works reliably on all platforms including x86/Debian where
    --dump-hw-params against /dev/null returns a read error.

    Strategy 2: aplay --dump-hw-params /dev/null -- attempts to open the device
    directly. Works on Pi/Raspbian but not on all Debian x86 systems.
    """
    # Strategy 1: check aplay -l output for our device
    try:
        result = subprocess.run(
            ["aplay", "-l"],
            capture_output=True,
            timeout=3
        )
        output = (result.stdout + result.stderr).decode("utf-8", errors="ignore")
        # ALSA_DEVICE is e.g. "hw:0,0" or "hw:CARD=ZD3,DEV=0"
        # Check both card number and card name forms
        dev = ALSA_DEVICE.lower()
        card_num = None
        card_name = None
        try:
            # hw:0,0 -> card 0
            parts = dev.replace("hw:", "").split(",")
            if parts[0].isdigit():
                card_num = parts[0]
            # hw:CARD=ZD3,DEV=0 -> ZD3
            for part in parts:
                if part.startswith("card="):
                    card_name = part.split("=", 1)[1]
        except Exception:
            pass
        for line in output.splitlines():
            ll = line.lower()
            if card_num and ("card " + card_num) in ll:
                return True
            if card_name and card_name.lower() in ll:
                return True
    except Exception as e:
        logger.debug("ALSA probe (aplay -l) failed: %s", e)

    # Strategy 2: dump-hw-params (works on Pi, may fail on x86 Debian)
    try:
        result = subprocess.run(
            ["aplay",
             "--device=" + ALSA_DEVICE,
             "--dump-hw-params",
             "/dev/null"],
            capture_output=True,
            timeout=3
        )
        output = (result.stdout + result.stderr).decode("utf-8", errors="ignore")
        if result.returncode == 0:
            return True
        if "HW Params" in output or "ACCESS" in output or "FORMAT" in output:
            return True
    except Exception as e:
        logger.debug("ALSA probe (dump-hw-params) failed: %s", e)

    return False


def _configure_audio_when_ready(attempt=0):
    """Probe the ALSA device and call configure_audio() once it is ready.

    Retries every 3 seconds up to 10 times (~30 seconds total).
    This mirrors Squeezelite's strategy of attempting to open the device
    before committing to exclusive mode, rather than relying on a fixed
    startup delay. Works for both Pi 4 (fast) and Pi 5 (slower cold boot).
    """
    MAX_ATTEMPTS  = 10
    RETRY_MS      = 3000

    if _probe_alsa_device():
        logger.info("ALSA device ready after %d probe attempt(s) -- configuring audio",
                    attempt + 1)
        configure_audio()
        return False   # stop GLib timer

    if attempt >= MAX_ATTEMPTS - 1:
        logger.error(
            "ALSA device not ready after %d attempts -- "
            "falling back to configure_audio() anyway", MAX_ATTEMPTS
        )
        configure_audio()
        return False

    logger.info(
        "ALSA device not ready (attempt %d/%d) -- retrying in %dms",
        attempt + 1, MAX_ATTEMPTS, RETRY_MS
    )
    GLib.timeout_add(RETRY_MS,
                     lambda: _configure_audio_when_ready(attempt + 1))
    return False


def configure_audio():
    player = APP_INSTANCE.player
    if not _native_audio_allowed("output_claim", source="configure-audio", player=player):
        logger.warning("Native output claim blocked before configure_audio")
        return False
    logger.info("Configuring audio output: driver=%s device=%s", ALSA_DRIVER, ALSA_DEVICE)
    previous = {
        "requested_driver": getattr(player, "requested_driver", None),
        "requested_device_id": getattr(player, "requested_device_id", None),
        "bit_perfect_mode": getattr(player, "bit_perfect_mode", False),
        "exclusive_lock_mode": getattr(player, "exclusive_lock_mode", False),
        "active_rate_switch": getattr(player, "active_rate_switch", False),
    }
    player.requested_driver    = ALSA_DRIVER
    player.requested_device_id = ALSA_DEVICE
    player.bit_perfect_mode    = True
    player.exclusive_lock_mode = True
    player.active_rate_switch  = True
    applied = player.set_output(ALSA_DRIVER, ALSA_DEVICE)
    if applied is False:
        for name, value in previous.items():
            setattr(player, name, value)
        logger.warning("Native output claim was not applied")
        return False
    return True


def start_http(stop_reader):
    with ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), ControlHandler) as server, DefaultSelector() as selector:
        server.socket.setblocking(False)
        selector.register(server, EVENT_READ)
        selector.register(stop_reader, EVENT_READ)
        logger.info("HTTP control server started on %s:%d", *server.server_address)
        while True:
            readable = {key.fileobj for key, _ in selector.select()}
            if stop_reader in readable:
                return
            if server in readable:
                # Use socketserver's normal dispatch after the listening socket becomes ready.
                server._handle_request_noblock()


@contextmanager
def _http_listener():
    stop_reader, stop_writer = socket.socketpair()
    with stop_reader, stop_writer:
        worker = threading.Thread(target=start_http, args=(stop_reader,), name="srova-http", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop_writer.close()  # EOF wakes the selector, including during listener startup.
            worker.join()


def open_session_trial(cache, backend, player, *, post=None):
    return _bind_session(cache, backend, player, post=post, host=False)


def open_session_host(cache, backend, player, *, post, transfer):
    """Explicit isolated owner. Native policy ABI is checked before attaching callbacks."""
    if not callable(post):
        raise TypeError("requires owner loop")
    return _bind_session(cache, backend, player, post=post, host=True, transfer=transfer)


def _bind_session(cache, backend, player, *, post, host, transfer=None):
    """Bind an isolated RAM trial before HTTP startup. Never attach to daily state."""
    if (cache is _tidal_ram or player is getattr(APP_INSTANCE, "player", None)
            or getattr(player, "_on_prepared_output_stop", None)
            or getattr(player, "_on_eos_callback", None) or getattr(cache, "_trial_owner", None)):
        raise RuntimeError("legacy or trial owner already present")
    return _new_session_owner(cache, backend, player, post=post, host=host, transfer=transfer)


def _new_session_owner(cache, backend, player, *, post, host, transfer):
    from playback_control import PlaybackControl
    from session_audio import SessionAudio, SessionRemote
    from uuid import uuid4

    io = SessionAudio(cache, backend, player, transfer=transfer)
    session = player.create_playback_session(immediate=True) if host else player.create_playback_session()
    control = PlaybackControl(session, io, lambda callback: remote.post(callback))
    remote = SessionRemote(control, io, uuid4().hex, host=host)
    remote.attach(post or GLib.idle_add)
    return remote


def session_trial_http(remote, *, timeout=3.0):
    """Opt in to loopback control of an open_session_trial instance only.

    Use as a context manager around the GLib loop. Supply server.url and
    server.headers to the test clients. The caller retains remote ownership.
    """
    from session_http import listen
    return listen(remote, timeout)


def main():
    global APP_INSTANCE, HTTP_PORT, HTTP_HOST, ALSA_DRIVER, ALSA_DEVICE, ALSA_DAC_NAME
    global _AUDIO_OUTPUT_SELECTED
    parser = argparse.ArgumentParser(description="TIDAL Extreme headless")
    parser.add_argument("--port",        type=int, default=None,    help="Player HTTP port")
    parser.add_argument("--host",        type=str, default="0.0.0.0", help="Player HTTP bind address")
    parser.add_argument("--log-level",   type=str, default="INFO",  help="Log level")
    parser.add_argument("--alsa-driver", type=str, default=None,    help="ALSA driver override (ALSA or alsa_mmap)")
    parser.add_argument("--alsa-device", type=str, default=None,    help="ALSA device override, e.g. hw:0,0")
    args = parser.parse_args()
    setup_logging()
    env_port = _load_srova_env_port()
    HTTP_PORT = env_port or args.port or 8081
    HTTP_HOST = str(args.host or "0.0.0.0").strip() or "0.0.0.0"
    if env_port and args.port and int(args.port) != int(env_port):
        logger.info("Using SROVA_PORT=%d from %s instead of CLI --port %d", env_port, _SROVA_ENV_FILE, args.port)
    saved_audio_output_loaded = _load_audio_output_config()
    force_cli_audio = str(os.environ.get("SROVA_FORCE_CLI_AUDIO", "") or "").strip().lower() in ("1", "true", "yes", "on")
    if saved_audio_output_loaded and (args.alsa_driver is not None or args.alsa_device is not None) and not force_cli_audio:
        logger.info(
            "Using Settings-saved audio output preference; ignoring CLI audio override. "
            "Set SROVA_FORCE_CLI_AUDIO=1 to force --alsa-driver/--alsa-device."
        )
    else:
        if args.alsa_driver is not None:
            ALSA_DRIVER = _validate_audio_driver(args.alsa_driver)
        if args.alsa_device is not None:
            ALSA_DEVICE = _validate_audio_device(args.alsa_device)
            ALSA_DAC_NAME = _resolve_dac_name(ALSA_DEVICE)
        if force_cli_audio and (
            args.alsa_driver is not None or args.alsa_device is not None
        ):
            with _AUDIO_OUTPUT_LOCK:
                _AUDIO_OUTPUT_SELECTED = True
    logger.info("Starting TIDAL Extreme headless runtime")

    # Silence routine Rust audio state chatter
    logging.getLogger("_rust.audio").setLevel(logging.WARNING)

    APP_INSTANCE = HeadlessApp()

    app_init_runtime.init_runtime(APP_INSTANCE)
    _install_native_audio_guard(APP_INSTANCE.player)
    APP_INSTANCE.player._on_rust_event = filtered_rust_event

    if os.environ.get("SROVA_SESSION_HOST", "1") != "1":
        raise ValueError("Extreme requires the Source Pages session host")
    APP_INSTANCE.backend._session_host_owned = True
    try:
        APP_INSTANCE.backend.try_load_session()
        logger.info("Tidal session restore attempted")
    except Exception:
        logger.warning("Session restore failed")

    # Restore persisted SROVA app settings
    _load_app_settings()
    _load_tidal_warp_setting()
    _load_tidal_storage_settings()

    import session_service
    service = session_service.bootstrap(sys.modules[__name__])
    _tidal_output_monitor = _tidal_memory_monitor_output()
    freeze_socket = os.environ.get("SROVA_RAM_DAILY_FREEZE_SOCKET") if _tidal_ram.ram_daily else None
    steady_freeze = None
    if freeze_socket:
        try:
            steady_freeze = SteadyPlaybackFreeze(freeze_socket)
        except RuntimeError as error:
            logger.warning("Could not start host freeze supervisor client: %s", error)
    if steady_freeze is not None:
        APP_INSTANCE.player._steady_playback_freeze = steady_freeze

    try:
        with _http_listener():
            _register_saved_audio_output_reresolve()
            # The saved preference is for status/UI. Intentional play opens the selected DAC.
            loop = GLib.MainLoop()
            _install_sigterm_main_loop_handler(loop)
            logger.info("Entering GLib main loop")
            loop.run()
    except KeyboardInterrupt:
        logger.info("Shutting down runtime")
    finally:
        if service is not None:
            link = getattr(APP_INSTANCE, "session_link", None)
            if link is not None:
                link.shutdown()
            if APP_INSTANCE.session_host is not link:
                APP_INSTANCE.session_host.shutdown()
        if steady_freeze is not None:
            steady_freeze.close()
        try:
            _tidal_ram.close()
        except Exception as error:
            logger.warning("TIDAL cache shutdown did not finish: %s", error)


if __name__ == "__main__":
    main()
