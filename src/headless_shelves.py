"""HTTP shelves and Explore backed by the shared account-scoped library cache."""

import threading
import time
from functools import partial
from hashlib import blake2s
from urllib.parse import parse_qs, urlparse

from headless_catalog import is_current_account


def handle_get(handler, main, static_path):
    options = (
        parse_qs(urlparse(handler.path).query)
        if static_path.removeprefix("/tidal/") in main._TIDAL_LIBRARY_CACHE_RESOURCES
        else {}
    )
    wait = options.get("wait") == ["1"]
    refresh = wait and options.get("refresh") == ["1"]
    # Legacy reads match the complete request target, including any query.
    path = static_path if wait else handler.path
    load = _LOADERS.get(path)
    if load is None:
        return False

    backend = main.APP_INSTANCE.backend
    identity = main._tidal_library_cache_account_identity(backend)
    resource = path.removeprefix("/tidal/")
    blocking = resource in ("home", "hires")
    if blocking:
        ttl = main.TTL_HOME
    elif resource == "featured":
        ttl = main.TTL_FEATURED
    else:
        ttl = main.TTL_PLAYLISTS
    _serve_shelf(
        handler,
        main,
        backend,
        identity,
        resource,
        partial(load, main, backend),
        ttl=ttl,
        wait=wait,
        refresh=refresh,
        legacy_blocking=blocking,
        radio_only=resource == "home" and wait and options.get("view") == ["radio"],
    )
    return True


def _serve_shelf(
    handler,
    main,
    backend,
    identity,
    resource,
    load,
    *,
    wait,
    refresh,
    ttl,
    legacy_blocking=False,
    radio_only=False,
):
    def fetch_result():
        if not is_current_account(main, backend, identity):
            return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH
        result = load()
        return result if is_current_account(main, backend, identity) else main._TIDAL_LIBRARY_CACHE_NO_PUBLISH

    if not wait and not legacy_blocking:
        if not is_current_account(main, backend, identity):
            handler._send_json([])
            return
        main._sync_tidal_library_cache_account(backend)
        cached = main.cache_get(resource)
        if not is_current_account(main, backend, identity):
            handler._send_json([])
            return
        if cached is not None:
            handler._send_json(cached)
            return
        handler._send_json([])
        if not is_current_account(main, backend, identity):
            return
        main._start_tidal_library_cache_worker(
            resource,
            fetch_result,
            ttl=ttl,
            publish_empty=True,
            account_backend=backend,
            expected_account=identity,
        )
        return

    result = main._TIDAL_LIBRARY_CACHE_NO_PUBLISH
    if is_current_account(main, backend, identity):
        result = main._start_tidal_library_cache_worker(
            resource,
            fetch_result,
            ttl=ttl,
            publish_empty=True,
            account_backend=backend,
            expected_account=identity,
            wait=True,
            refresh=refresh,
        )
    if not is_current_account(main, backend, identity):
        result = main._TIDAL_LIBRARY_CACHE_NO_PUBLISH
    if not wait:
        handler._send_json([] if result is main._TIDAL_LIBRARY_CACHE_NO_PUBLISH else result)
        return

    headers = {"X-Tidal-Library-Account": main._tidal_library_account_marker(identity)}
    if result is main._TIDAL_LIBRARY_CACHE_NO_PUBLISH:
        handler._send_json(
            {"error": "tidal_library_unavailable"},
            no_store=True,
            status=503,
            headers=headers,
        )
    else:
        if radio_only:
            # Filter only this response. Regular home requests use the complete cached page.
            result = [
                s for s in result if " ".join(s.get("title", "").lower().split()) == "personal radio stations"
            ]
        handler._send_json(result, no_store=True, headers=headers)


def explore(handler, main, path):
    backend = main.APP_INSTANCE.backend
    identity = main._tidal_library_cache_account_identity(backend)
    options = parse_qs(urlparse(handler.path).query)
    refresh = options.get("refresh") == ["1"]
    if path == "/tidal/explore/playlists":

        def load_playlists():
            page = backend.get_explore_category("Top", "pages/explore_top_music", include_sections=True)
            return {"items": [item for item in page["items"] if item["type"] == "Playlist"]}

        return _serve_shelf(
            handler,
            main,
            backend,
            identity,
            "explore-playlists",
            load_playlists,
            ttl=main.TTL_FEATURED,
            wait=True,
            refresh=refresh,
        )

    headers = {"X-Tidal-Library-Account": main._tidal_library_account_marker(identity)}
    if path == "/tidal/explore/categories":
        index = main._start_tidal_library_cache_worker(
            "explore-categories",
            lambda: main._tidal_explore_index(backend, identity),
            ttl=main.TTL_EXPLORE_CATEGORIES,
            publish_empty=True,
            account_backend=backend,
            wait=True,
            expected_account=identity,
            refresh=refresh,
            retain_ready_on_refresh=True,
        )
        if index is not main._TIDAL_LIBRARY_CACHE_NO_PUBLISH and is_current_account(main, backend, identity):
            handler._send_json(
                {"categories": [item["category"] for item in index]}, no_store=True, headers=headers
            )
            return
    else:
        category_id = options.get("id", [""])[0]
        with main._CACHE_LOCK:
            current_identity = main._tidal_library_cache_account_identity(backend)
            main._sync_tidal_library_cache_account_locked(current_identity)
            index = main._cache_get_locked("explore-categories") if current_identity == identity else None
            selected = next((item for item in index or () if item["category"]["id"] == category_id), None)
        if selected is None:
            handler._send_json(
                {"error": "tidal_explore_category_not_found"},
                no_store=True,
                status=404,
                headers=headers,
            )
            return
        category = selected["category"]
        section_id = options.get("section", [""])[0]

        def read_explore_page(label, path, cache_id, refresh_page):
            return main._start_tidal_library_cache_worker(
                "explore-category",
                lambda: backend.get_explore_category(label, path, include_sections=True),
                ttl=main.TTL_FEATURED,
                publish_empty=True,
                account_backend=backend,
                wait=True,
                cache_key="explore-category:" + cache_id,
                expected_account=identity,
                refresh=refresh_page,
                retain_ready_on_refresh=True,
            )

        page = read_explore_page(category["label"], selected["path"], category_id, refresh and not section_id)
        if page is not main._TIDAL_LIBRARY_CACHE_NO_PUBLISH and is_current_account(main, backend, identity):
            sections = []
            more = {}
            for module in page["sections"]:
                section = {"title": module["title"], "items": module["items"]}
                path = main._tidal_explore_page_path(module.get("more_path"))
                if path and section["title"]:
                    key = blake2s(
                        (category_id + "\0" + path).encode("utf-8"),
                        key=main._TIDAL_LIBRARY_ACCOUNT_KEY,
                        digest_size=16,
                    ).hexdigest()
                    more[key] = (section["title"], path)
                    section["more_id"] = key
                sections.append(section)
            if not section_id:
                handler._send_json(
                    {"category": category, "items": page["items"], "sections": sections},
                    no_store=True,
                    headers=headers,
                )
                return
            if section_id not in more:
                handler._send_json(
                    {"error": "tidal_explore_section_not_found"}, no_store=True, status=404, headers=headers
                )
                return
            label, path = more[section_id]
            detail = read_explore_page(label, path, category_id + ":" + section_id, refresh)
            if detail is not main._TIDAL_LIBRARY_CACHE_NO_PUBLISH and is_current_account(
                main, backend, identity
            ):
                handler._send_json(
                    {
                        "category": category,
                        "section": {"id": section_id, "label": label},
                        "items": detail["items"],
                        "sections": [
                            {"title": module["title"], "items": module["items"]}
                            for module in detail["sections"]
                        ],
                    },
                    no_store=True,
                    headers=headers,
                )
                return
    handler._send_json(
        {"error": "tidal_explore_unavailable"},
        no_store=True,
        status=503,
        headers=headers,
    )


def _myplaylists(main, backend):
    result = []
    try:
        import requests as _req

        # Bypass tidalapi's blocking user.favorites.playlists() call.
        # Call the Tidal v2 REST API directly with a hard timeout so
        # this thread can never hang indefinitely.

        access_token = getattr(backend.session, "access_token", None)
        if not access_token:
            main.logger.warning("bg playlists: no access token available")
            return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH

        base = "https://api.tidal.com/v2/"
        try:
            cfg_base = getattr(getattr(backend.session, "config", None), "api_v2_location", None)
            if cfg_base:
                base = cfg_base.rstrip("/") + "/"
        except Exception:
            pass

        headers = {"Authorization": "Bearer " + access_token}
        session_user = getattr(getattr(backend, "session", None), "user", None)
        current_user_id = str(getattr(session_user, "id", "") or "").strip()

        limit = 50
        seen_ids = set()
        cursor = None  # Tidal v2 uses cursor-based pagination

        while True:
            params = {
                "folderId": "root",
                "includeOnly": "PLAYLIST",
                "limit": limit,
                "order": "NAME",
                "orderDirection": "ASC",
            }
            # Use cursor if we have one, otherwise start from offset 0
            if cursor:
                params["cursor"] = cursor
            else:
                params["offset"] = 0

            try:
                resp = _req.get(
                    base + "my-collection/playlists/folders", headers=headers, params=params, timeout=10
                )
                resp.raise_for_status()
                data = resp.json()
            except Exception as re:
                main.logger.warning("bg playlists: API request failed: %s", re)
                return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH

            items = data.get("items")
            if not isinstance(items, list):
                return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH
            if not items:
                break

            new_this_page = 0
            for item in items:
                pl = item.get("data") or item
                pid = str(pl.get("uuid") or pl.get("id") or "").strip()
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                new_this_page += 1
                result.append(_playlist_row(main, pl, pid, current_user_id))

            total = data.get("totalNumberOfItems") or data.get("total") or data.get("totalCount") or 0

            # Try to get next cursor from response
            next_cursor = (
                data.get("cursor")
                or data.get("nextCursor")
                or data.get("next_cursor")
                or (data.get("metadata") or {}).get("cursor")
                or None
            )

            main.logger.info(
                "bg playlists: got=%d new=%d total=%d accumulated=%d cursor=%s",
                len(items),
                new_this_page,
                total,
                len(result),
                bool(next_cursor),
            )

            # If all items this page were duplicates, pagination isn't advancing
            if new_this_page == 0:
                main.logger.warning("bg playlists: all items on this page were duplicates -- stopping")
                return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH

            cursor = next_cursor if next_cursor else None

            # Stop conditions
            if len(items) < limit:
                break
            if total > 0 and len(result) >= total:
                break

        main.logger.info("bg playlists: fetched %d playlists", len(result))
        return result
    except Exception as e:
        main.logger.warning("bg playlists fetch failed: %s", e)
        return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH


def _playlist_row(main, pl, pid, current_user_id):
    name = str(pl.get("title") or pl.get("name") or "").strip()
    num_tracks = pl.get("numberOfTracks") or pl.get("num_tracks") or 0
    sub = str(num_tracks) + " tracks" if num_tracks else ""
    img_url = main.TidalBackend.catalog_artwork(pl)
    last_updated = str(pl.get("lastUpdated") or pl.get("lastModifiedAt") or "")
    created_at = str(pl.get("createdAt") or pl.get("created") or "")

    creator = pl.get("creator")
    if not isinstance(creator, dict):
        creator = {}
    creator_id = str(creator.get("id") or "").strip()
    playlist_editable = bool(current_user_id and creator_id and current_user_id == creator_id)
    return {
        "id": pid,
        "name": name,
        "num_tracks": num_tracks,
        "sub_title": sub,
        "image_url": img_url,
        "image_fallback_url": main.TidalBackend.catalog_artwork(pl, playlist_wide=True),
        "last_updated": last_updated,
        "created_at": created_at,
        "creator_id": creator_id,
        "playlist_editable": playlist_editable,
    }


def _myalbums(main, backend):
    try:
        albums = backend.get_recent_albums(limit=2000, raise_on_error=True)
        # Sort by add-date descending (most recently liked first).
        # user_date_added is a datetime on tidalapi objects; fall back
        # to reversed() order if the attribute is not present.
        try:
            albums = sorted(albums, key=lambda a: getattr(a, "user_date_added", None) or 0, reverse=True)
        except Exception:
            albums = list(reversed(albums))
        result = []
        for a in albums:
            image_url = main._safe_artwork(backend, a, 320)
            artist_name = ""
            try:
                artist_name = main._safe_str(a.artist.name if a.artist else "")
            except Exception:
                pass
            result.append(
                {
                    "id": getattr(a, "id", None),
                    "name": main._safe_str(getattr(a, "name", "")),
                    "sub_title": artist_name,
                    "image_url": image_url,
                    "quality": main._quality_badge(a),
                    "type": "Album",
                }
            )
        main.logger.info("myalbums: fetched %d albums", len(result))
        return result
    except Exception as e:
        main.logger.warning("myalbums fetch failed: %s", e)
        return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH


def _mysongs(main, backend):
    try:
        tracks = backend.get_favorite_tracks(limit=500, raise_on_error=True)
        # Sort by add-date descending (most recently liked first).
        try:
            tracks = sorted(tracks, key=lambda t: getattr(t, "user_date_added", None) or 0, reverse=True)
        except Exception:
            tracks = list(reversed(tracks))
        result = []
        for t in tracks:
            cover_url = _cover_from_track_obj(t) or ""
            artist_name = ""
            try:
                artist_obj = getattr(t, "artist", None)
                artist_name = main._safe_str(artist_obj.name) if artist_obj else ""
            except Exception:
                pass
            result.append(
                {
                    "id": getattr(t, "id", None),
                    "name": main._safe_str(getattr(t, "name", "")),
                    "sub_title": artist_name,
                    "image_url": cover_url,
                    "duration": int(getattr(t, "duration", 0) or 0),
                    "quality": main._quality_badge(t),
                    "type": "Track",
                }
            )
        main.logger.info("mysongs: fetched %d tracks", len(result))
        return result
    except Exception as e:
        main.logger.warning("mysongs fetch failed: %s", e)
        return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH


def _item_type(item, obj, *, featured=False):
    default = "" if featured else "Album"
    raw_type = item.get("type") or (type(obj).__name__ if obj else default)
    label = str(raw_type).lower()
    # Featured pages use a different priority and don't contain artist rows.
    kinds = (
        ("Track", "Album", "Playlist", "Mix") if featured else ("Playlist", "Mix", "Track", "Album", "Artist")
    )
    return next((kind for kind in kinds if kind.lower() in label), None)


def _duration(kind, obj):
    if kind == "Track" and obj is not None:
        try:
            return int(getattr(obj, "duration", 0) or 0) or None
        except Exception:
            pass
    return None


def _home(main, backend):
    sections_out = []
    sections = backend.get_home_page(raise_on_error=True)
    for sec in sections:
        sec_title = main._safe_str(sec.get("title"))
        if main._home_section_excluded(sec_title):
            main.logger.debug("Home: skipping excluded section %r", sec_title)
            continue
        items = []
        for it in sec.get("items", []):
            obj = it.get("obj")
            type_str = _item_type(it, obj)
            if not type_str:
                continue
            duration = _duration(type_str, obj)
            image_url = main.TidalBackend.catalog_artwork(it) or main.TidalBackend.catalog_artwork(obj)
            items.append(
                {
                    "name": main._safe_str(it.get("name")),
                    "sub_title": main._safe_str(it.get("sub_title")),
                    "image_url": image_url,
                    "id": getattr(obj, "id", None) or getattr(obj, "artifact_id", None),
                    "type": type_str,
                    "quality": main._quality_badge(obj) if obj is not None else None,
                    "duration": duration,
                }
            )
            if type_str == "Playlist":
                items[-1]["image_fallback_url"] = main.TidalBackend.catalog_artwork(
                    {"image_url": it.get("image_fallback_url")}
                ) or main.TidalBackend.catalog_artwork(obj, playlist_wide=True)
            if type_str == "Mix":
                radio_kind = it.get("radio_kind") or main.TidalBackend.explore_radio_kind(obj)
                if radio_kind:
                    items[-1]["radio_kind"] = radio_kind
        if items:
            sections_out.append({"title": sec_title, "items": items})
    return sections_out


def _hires(main, backend):
    sections_out = []
    sections = backend.get_hires_page(raise_on_error=True)
    for sec in sections:
        items = []
        for it in sec.get("items", []):
            obj = it.get("obj")
            type_str = _item_type(it, obj)
            if not type_str:
                continue
            duration = _duration(type_str, obj)
            items.append(
                {
                    "name": main._safe_str(it.get("name")),
                    "sub_title": main._safe_str(it.get("sub_title")),
                    "image_url": it.get("image_url"),
                    "id": getattr(obj, "id", None) or getattr(obj, "artifact_id", None),
                    "type": type_str,
                    "quality": main._quality_badge(obj) if obj is not None else "HI-RES",
                    "duration": duration,
                }
            )
        sections_out.append({"title": main._safe_str(sec.get("title")), "items": items})
    return sections_out


def _featured(main, backend):
    pages = {}

    def _fetch_page(name, fetch_page):
        try:
            pages[name] = fetch_page(raise_on_error=True)
        except Exception as e:
            main.logger.warning("Featured %s page failed: %s", name, e)

    top_worker = threading.Thread(
        target=_fetch_page,
        args=("top", backend.get_top_page),
        daemon=True,
    )
    new_worker = threading.Thread(
        target=_fetch_page,
        args=("new", backend.get_new_page),
        daemon=True,
    )
    top_worker.start()
    new_worker.start()
    deadline = time.monotonic() + main._TIDAL_LIBRARY_WAIT_SECONDS
    for worker in (top_worker, new_worker):
        worker.join(timeout=max(0, deadline - time.monotonic()))
    pages = dict(pages)

    top = _process_page(main, backend, pages.get("top", []))
    new = _process_page(main, backend, pages.get("new", []))

    top_tracks = _pick(top, "Track")
    top_albums = _pick(top, "Album")
    # Top Hits: second track section, else first mix/playlist from top
    top_hits = _pick(top, "Track", exclude=[top_tracks] if top_tracks else [])
    if not top_hits:
        top_hits = _pick(top, "Mix") or _pick(top, "Playlist")
    new_tracks = _pick(new, "Track")
    new_albums = _pick(new, "Album")

    wanted = [
        ("Top Tracks", top_tracks),
        ("Top Albums", top_albums),
        ("Top Hits", top_hits),
        ("New Tracks", new_tracks),
        ("New Albums", new_albums),
    ]
    result = []
    for title, sec in wanted:
        if sec:
            result.append(
                {
                    "title": title,
                    "items": [{k: v for k, v in it.items() if k != "_dominant"} for it in sec["items"]],
                }
            )

    if not result and len(pages) < 2:
        return main._TIDAL_LIBRARY_CACHE_NO_PUBLISH
    return result


def _cover_from_track_obj(track_obj):
    """Extract album cover URL from a real tidalapi Track object."""
    try:
        album_obj = getattr(track_obj, "album", None)
        for attr in ("cover", "image", "squareImage", "imageId"):
            cid = getattr(album_obj, attr, None) if album_obj else None
            if cid and str(cid).strip():
                return "https://resources.tidal.com/images/" + str(cid).replace("-", "/") + "/320x320.jpg"
    except Exception:
        pass
    return None


def _resolve_track_covers(backend, items):
    """Parallel-fetch real Track objects for items with no cover."""
    to_resolve = [
        (i, it)
        for i, it in enumerate(items)
        if it["type"] == "Track" and not it.get("image_url") and it.get("id")
    ]
    if not to_resolve:
        return
    cover_lock = threading.Lock()
    cover_results = {}

    def _fetch(idx, item_id):
        try:
            track_obj = backend.session.track(item_id)
            url = _cover_from_track_obj(track_obj)
            if url:
                with cover_lock:
                    cover_results[idx] = url
        except Exception:
            pass

    threads = [threading.Thread(target=_fetch, args=(i, it["id"]), daemon=True) for i, it in to_resolve]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=8)
    for idx, url in cover_results.items():
        items[idx]["image_url"] = url


def _process_page(main, backend, raw_sections):
    """Convert page sections to our standard item format."""
    skip_titles = ("albums you'll enjoy",)
    out = []
    for sec in raw_sections:
        sec_title_lc = str(sec.get("title", "")).strip().lower()
        if any(ex in sec_title_lc for ex in skip_titles):
            main.logger.debug("Featured: skipping excluded section %r", sec.get("title"))
            continue
        items = []
        for it in sec.get("items", []):
            obj = it.get("obj")
            type_str = _item_type(it, obj, featured=True)
            if not type_str:
                continue
            duration = _duration(type_str, obj)
            # image_url: use what the page gave us, or try
            # main._safe_artwork on the obj as a quick attempt.
            # Missing Track covers are resolved below via
            # _resolve_track_covers() which fetches real Track objects.
            image_url = it.get("image_url")
            if not image_url and obj is not None:
                try:
                    image_url = main._safe_artwork(backend, obj, 320) or None
                except Exception:
                    pass
            items.append(
                {
                    "name": main._safe_str(it.get("name")),
                    "sub_title": main._safe_str(it.get("sub_title")),
                    "image_url": image_url,
                    "id": getattr(obj, "id", None) or getattr(obj, "artifact_id", None),
                    "type": type_str,
                    "quality": main._quality_badge(obj) if obj is not None else None,
                    "duration": duration,
                }
            )
            if type_str == "Mix":
                radio_kind = it.get("radio_kind") or main.TidalBackend.explore_radio_kind(obj)
                if radio_kind:
                    items[-1]["radio_kind"] = radio_kind
        # Resolve any Track items that still have no cover
        _resolve_track_covers(backend, items)
        if items:
            out.append(
                {
                    "title": sec.get("title", ""),
                    "items": items,
                    "_dominant": max(
                        set(x["type"] for x in items), key=lambda t: sum(1 for x in items if x["type"] == t)
                    ),
                }
            )
    return out


def _pick(processed, dominant, exclude=None):
    """Pick first section whose dominant item type matches."""
    exclude = exclude or []
    for sec in processed:
        if sec in exclude:
            continue
        if sec.get("_dominant") == dominant:
            return sec
    return None


_LOADERS = {
    "/tidal/myplaylists": _myplaylists,
    "/tidal/myalbums": _myalbums,
    "/tidal/mysongs": _mysongs,
    "/tidal/home": _home,
    "/tidal/hires": _hires,
    "/tidal/featured": _featured,
}
