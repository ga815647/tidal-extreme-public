"""Read TIDAL catalog details without changing the playback queue."""

import re
import threading
from urllib.parse import parse_qs, unquote, urlparse


def is_current_account(main, backend, identity):
    # Sign-out clears credentials in place. Sign-in can replace the whole backend.
    return backend is main.APP_INSTANCE.backend and identity == main._tidal_library_cache_account_identity(
        backend
    )


def send_detail(
    handler, main, backend, identity, payload, *, cache_key=None, tracks_only=False, removed_playlists=None
):
    if not is_current_account(main, backend, identity):
        handler._send_json({"error": "tidal_account_changed"}, no_store=True, status=409)
        return
    if cache_key and not main.cache_set(
        cache_key, payload, main.TTL_TRACKS, removed_playlists=removed_playlists
    ):
        handler._send_json({"error": "tidal_library_unavailable"}, no_store=True, status=503)
        return
    headers = {"X-Tidal-Library-Account": main._tidal_library_account_marker(identity)}
    handler._send_json(payload["tracks"] if tracks_only else payload, no_store=True, headers=headers)


def complete_playlist(handler, main):
    query = parse_qs(urlparse(handler.path).query)
    provider = str((query.get("provider") or [""])[0]).strip().lower()
    playlist_id = str((query.get("playlist_id") or query.get("id") or [""])[0]).strip()
    try:
        payload = main._complete_streaming_playlist_payload(
            provider,
            playlist_id,
            tidal_backend=getattr(main.APP_INSTANCE, "backend", None) if provider == "tidal" else None,
        )
        handler._send_json(payload, no_store=True)
    except ValueError as exc:
        handler._send_json({"ok": False, "error": "invalid_request", "message": str(exc)}, no_store=True)
    except Exception as exc:
        main.logger.warning(
            "Complete playlist resolution failed: provider=%s playlist=%s type=%s",
            provider,
            playlist_id,
            type(exc).__name__,
        )
        handler._send_json(
            {
                "ok": False,
                "error": "playlist_unavailable",
                "provider": provider if provider == "tidal" else "",
                "playlist_id": playlist_id,
                "message": "Playlist could not be loaded completely.",
            },
            no_store=True,
        )


def handle_get(handler, main):
    """Match the original request target. Only playlists and mixes decode their IDs."""
    path = handler.path
    if path.startswith("/tidal/artist/") and path.endswith("/albums"):
        _discography(handler, main, path.rstrip("/").split("/")[-2])
    elif path.startswith("/tidal/radio/artist/"):
        _radio(handler, main, "artist", path.split("/")[-1])
    elif path.startswith("/tidal/radio/track/"):
        _radio(handler, main, "track", path.split("/")[-1])
    elif path.startswith("/tidal/artist/"):
        _artist(handler, main, path.split("/")[-1])
    elif path.startswith("/tidal/album/"):
        _album(handler, main, path.split("/")[-1])
    elif path.startswith("/tidal/playlist/"):
        _playlist(handler, main, unquote(urlparse(path).path.rsplit("/", 1)[-1]))
    elif path.startswith("/tidal/mix/"):
        mix_url = urlparse(path)
        mix_id = unquote(mix_url.path.rsplit("/", 1)[-1])
        _mix(handler, main, mix_id, parse_qs(mix_url.query).get("artwork") == ["1"])
    else:
        return False
    return True


def _account(handler, main, backend):
    identity = main._tidal_library_cache_account_identity(backend)
    if identity == "logged-out":
        handler._send_json({"error": "tidal_login_required"}, no_store=True, status=401)
        return None
    return identity


def _discography(handler, main, artist_id):
    backend = main.APP_INSTANCE.backend
    identity = _account(handler, main, backend)
    if identity is None:
        return
    cache_key = f"artist_discog:{main._tidal_library_account_marker(identity)}:{artist_id}"
    cached = main.cache_get(cache_key)
    if cached is not None:
        main.logger.info("Cache HIT: artist discog %s", artist_id)
        send_detail(handler, main, backend, identity, cached)
        return
    main.logger.info("Cache MISS: artist discog %s", artist_id)
    try:
        artist = backend.session.artist(artist_id)
        data = _artist_albums(main, backend, artist)
    except Exception as e:
        main.logger.warning("Artist discography fetch failed: %s", e)
        handler._send_json({"error": "artist_albums_unavailable"}, no_store=True, status=503)
        return
    send_detail(handler, main, backend, identity, data, cache_key=cache_key)


def _check_artist_row(row):
    # Projection drops SDK error fields. Reject them before caching a seemingly
    # valid row, and accept only IDs the browser can represent exactly.
    item_id = getattr(row, "id", None)
    if not (
        type(item_id) is int and 0 < item_id < 2**53
        or isinstance(item_id, str) and re.fullmatch(r"[1-9][0-9]*", item_id)
    ):
        raise ValueError("Invalid artist item ID")
    if (
        hasattr(row, "error")
        or getattr(row, "ok", True) is False
        or getattr(row, "complete", True) is False
        or getattr(row, "source", "tidal") != "tidal"
    ):
        raise ValueError("Invalid artist item")


def _artist_releases(artist, *methods):
    # Older SDKs may lack a section altogether. A failed lookup, unlike
    # an unsupported section or a confirmed empty list, must stay retryable.
    failure = None
    empty = False
    for method in methods:
        try:
            fetch = getattr(artist, method, None)
            if not callable(fetch):
                continue
            rows = fetch()
            if isinstance(rows, (dict, str, bytes)):
                raise ValueError("Invalid artist releases")
            releases = list(rows)
            if not releases:
                empty = True
                continue
            for row in releases:
                _check_artist_row(row)
                name = getattr(row, "name", None)
                if not callable(name) and (not isinstance(name, str) or not name.strip()):
                    raise ValueError("Invalid artist release")
            return releases
        except Exception as exc:
            failure = exc
    if empty:
        return []
    if failure is not None:
        raise failure
    return None


def _artist_albums(main, backend, artist):
    albums = _artist_releases(artist, "get_albums", "albums")
    eps = _artist_releases(artist, "get_albums_ep_singles", "get_eps_and_singles")
    if eps is None:  # Some SDKs expose only the newer spelling, without the legacy alias.
        eps = _artist_releases(artist, "get_ep_singles")
    if albums is None and eps is None:
        raise RuntimeError("Artist discography unavailable")
    releases = (albums or []) + (eps or [])
    seen_ids = set()
    data = []
    for a in releases:
        aid = getattr(a, "id", None)
        if not aid or str(aid) in seen_ids:
            continue
        seen_ids.add(str(aid))
        release_date = ""
        try:
            rd = getattr(a, "release_date", None)
            if rd:
                release_date = str(rd)[:10]
        except Exception:
            pass
        album_type = "ALBUM"
        try:
            at = getattr(a, "type", None) or getattr(a, "album_type", None)
            if at:
                album_type = str(at).upper().split(".")[-1]
        except Exception:
            pass
        name = main._safe_str(a.name)
        if not name.strip():
            raise ValueError("Invalid artist release name")
        data.append(
            {
                "id": aid,
                "name": name,
                "image_url": main._safe_artwork(backend, a, 320),
                "release_date": release_date,
                "num_tracks": int(getattr(a, "num_tracks", 0) or 0),
                "type": album_type,
            }
        )
    return _best_editions(data, releases)


def _best_editions(data, releases):
    # Second-pass dedup: among editions with the same normalised title
    # keep the highest-quality version (HI-RES > LOSSLESS > HIGH > unknown).
    def _norm_title(t):
        return re.sub(r"[^a-z0-9]", "", str(t or "").lower())

    def _quality_rank(a):
        aq = str(getattr(a, "audio_quality", "") or "").upper()
        if any(x in aq for x in ("HI_RES_LOSSLESS", "HI_RES", "MASTER")):
            return 3
        if any(x in aq for x in ("HIGH_LOSSLESS", "LOSSLESS")):
            return 2
        if "HIGH" in aq:
            return 1
        return 0

    # Build a quality-ranked map: norm_title -> (rank, data_dict)
    title_map = {}  # norm_title -> (rank, data_dict)
    album_obj_map = {}  # aid -> tidalapi album object (for quality lookup)
    for a in releases:
        aid = str(getattr(a, "id", "") or "")
        if aid:
            album_obj_map[aid] = a

    for item in data:
        key = _norm_title(item["name"])
        if not key:
            continue
        aid = str(item.get("id") or "")
        rank = _quality_rank(album_obj_map.get(aid))
        if key not in title_map or rank > title_map[key][0]:
            title_map[key] = (rank, item)

    # Reconstruct in original order, one entry per title
    seen_titles = set()
    deduped = []
    for item in data:
        key = _norm_title(item["name"])
        if not key or key in seen_titles:
            continue
        seen_titles.add(key)
        deduped.append(title_map[key][1])
    return deduped


def _radio(handler, main, kind, item_id):
    backend = main.APP_INSTANCE.backend
    identity = _account(handler, main, backend)
    if identity is None:
        return
    try:
        fetch = backend.get_artist_radio_tracks if kind == "artist" else backend.get_track_radio_tracks
        tracks = fetch(item_id, limit=100, raise_on_error=True)
        data = main._build_track_list(tracks, show_artist=True)
        send_detail(
            handler,
            main,
            backend,
            identity,
            {
                "ok": True,
                "source": "tidal",
                "type": "radio-" + kind,
                "tracks": data,
            },
        )
    except Exception as e:
        main.logger.warning(f"TIDAL {kind.title()} Radio fetch failed: %s", e)
        send_detail(
            handler,
            main,
            backend,
            identity,
            {
                "ok": False,
                "source": "tidal",
                "type": "radio-" + kind,
                "tracks": [],
                "error": str(e),
            },
        )


def _artist(handler, main, artist_id):
    backend = main.APP_INSTANCE.backend
    identity = _account(handler, main, backend)
    if identity is None:
        return
    cache_key = f"artist:{main._tidal_library_account_marker(identity)}:{artist_id}"
    cached = main.cache_get(cache_key)
    if cached is not None:
        main.logger.info("Cache HIT: artist %s", artist_id)
        send_detail(handler, main, backend, identity, cached)
        return
    main.logger.info("Cache MISS: artist %s", artist_id)
    try:
        tracks = backend.get_artist_top_tracks(artist_id, limit=10, raise_on_error=True)
        for track in tracks:
            _check_artist_row(track)
        data = main._build_track_list(tracks, show_artist=True)
    except Exception as e:
        main.logger.warning("Artist top tracks fetch failed: %s", e)
        handler._send_json({"error": "artist_tracks_unavailable"}, no_store=True, status=503)
        return
    send_detail(handler, main, backend, identity, data, cache_key=cache_key)


def _album(handler, main, album_id):
    backend = main.APP_INSTANCE.backend
    identity = _account(handler, main, backend)
    if identity is None:
        return
    marker = main._tidal_library_account_marker(identity)
    cache_key = f"album:{marker}:{album_id}"
    cached = main.cache_get(cache_key)
    if cached is not None:
        main.logger.info("Cache HIT: album %s", album_id)
        send_detail(handler, main, backend, identity, cached)
        return
    main.logger.info("Cache MISS: album %s", album_id)
    try:
        album = backend.session.album(album_id)
        tracks = album.tracks()
        data = main._build_track_list(tracks, show_artist=False)
        # Wrap with album artist info so the UI can make the artist name clickable
        album_artist_id = ""
        album_artist_name = ""
        try:
            artist_obj = getattr(album, "artist", None)
            if artist_obj:
                album_artist_id = str(getattr(artist_obj, "id", "") or "")
                album_artist_name = str(getattr(artist_obj, "name", "") or "")
        except Exception:
            pass
        result = {
            "tracks": data,
            "artist_id": album_artist_id,
            "artist_name": album_artist_name,
            "collection_cover": main.TidalBackend.catalog_artwork(album),
        }
        send_detail(handler, main, backend, identity, result, cache_key=cache_key)
    except Exception as e:
        main.logger.warning("Album track fetch failed: %s", e)
        send_detail(handler, main, backend, identity, {"error": str(e)})


def _playlist(handler, main, playlist_id):
    backend = main.APP_INSTANCE.backend
    identity = _account(handler, main, backend)
    if identity is None:
        return
    # Keep the existing mutation invalidation prefix.
    cache_key = f"playlist:{playlist_id}:{main._tidal_library_account_marker(identity)}"
    with main._playlist_cache_read(cache_key) as (cached, removed):
        if cached is not None:
            send_detail(handler, main, backend, identity, cached)
            return
        try:
            result = main._complete_streaming_playlist_payload("tidal", playlist_id, tidal_backend=backend)
            send_detail(
                handler, main, backend, identity, result, cache_key=cache_key, removed_playlists=removed
            )
        except Exception as e:
            main.logger.warning("Playlist track fetch failed: %s", e)
            handler._send_json({"error": str(e)})


def _mix(handler, main, mix_id, with_artwork):
    backend = main.APP_INSTANCE.backend
    identity = _account(handler, main, backend)
    if identity is None:
        return
    marker = main._tidal_library_account_marker(identity)
    cache_key = f"mix:{marker}:{mix_id}"
    cached = main.cache_get(cache_key)
    if cached is not None:
        main.logger.info("Cache HIT: mix %s", mix_id)
        send_detail(handler, main, backend, identity, cached if with_artwork else cached["tracks"])
        return
    main.logger.info("Cache MISS: mix %s", mix_id)
    try:
        mix = backend.session.mix(mix_id)
        tracks = mix.items()
        data = {
            "tracks": main._build_track_list(tracks, show_artist=True),
            "collection_cover": main.TidalBackend.catalog_artwork(mix, detail=True),
        }
        send_detail(handler, main, backend, identity, data, cache_key=cache_key, tracks_only=not with_artwork)
    except Exception as e:
        main.logger.warning("Mix track fetch failed: %s", e)
        send_detail(handler, main, backend, identity, {"error": str(e)})


def lyrics(handler, main, static_path):
    track_id = static_path.removeprefix("/tidal/lyrics/")
    if re.fullmatch(r"[0-9]{1,20}", track_id) is None:
        handler._send_json({"error": "invalid_track_id"}, no_store=True, status=400)
        return
    backend = getattr(main.APP_INSTANCE, "backend", None)
    identity = _account(handler, main, backend)
    if identity is None:
        return
    try:
        payload = main._lyrics_payload_from_text(backend.get_lyrics(track_id, raise_provider_error=True))
    except Exception as error:
        main.logger.warning("TIDAL lyrics fetch failed: %s", type(error).__name__)
        handler._send_json({"error": "tidal_lyrics_unavailable"}, no_store=True, status=503)
        return
    send_detail(handler, main, backend, identity, payload)


def handle_favorites(handler, main):
    if handler.path == "/tidal/favorites/ids":
        backend = main.APP_INSTANCE.backend
        handler._send_json(
            {
                "track_ids": list(backend.fav_track_ids),
                "album_ids": list(backend.fav_album_ids),
                "artist_ids": list(backend.fav_artist_ids),
            }
        )
    elif handler.path.startswith("/tidal/favorite/track/"):
        _toggle_favorite(handler, main, "track")
    elif handler.path.startswith("/tidal/favorite/album/"):
        _toggle_favorite(handler, main, "album")
    elif handler.path.startswith("/tidal/favorite/artist/"):
        _toggle_favorite(handler, main, "artist")
    else:
        return False
    return True


def _toggle_favorite(handler, main, kind):
    item_id = handler.path.split("/")[-1]
    backend = main.APP_INSTANCE.backend
    if kind == "track":
        new_state = not backend.is_track_favorite(item_id)
    elif kind == "album":
        new_state = not backend.is_favorite(item_id)
    else:
        new_state = not backend.is_artist_favorite(item_id)

    def update_ids(add):
        ids = getattr(backend, f"fav_{kind}_ids")
        if add:
            ids.add(str(item_id))
        else:
            ids.discard(str(item_id))

    def publish():
        if kind == "track":
            ok = backend.toggle_track_favorite(item_id, add=new_state)
        elif kind == "album":
            ok = backend.toggle_album_favorite(item_id, add=new_state)
        else:
            ok = backend.toggle_artist_favorite(item_id, add=new_state)
        if not ok:
            update_ids(not new_state)
        elif kind == "track":
            main.cache_invalidate("mysongs")
        elif kind == "album":
            main.cache_invalidate("myalbums")

    # Legacy clients expect an immediate optimistic response.
    update_ids(new_state)
    threading.Thread(target=publish, daemon=True).start()
    handler._send_json({"is_favorite": new_state, "id": item_id})
