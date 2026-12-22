"""TIDAL catalog and collection search, including the mobile response projections."""

from urllib.parse import parse_qs, urlparse

from headless_catalog import is_current_account, send_detail


def _empty_result(*, ok):
    return {
        "ok": ok,
        "artists": [],
        "albums": [],
        "tracks": [],
        "playlists": [],
        "top_hit": None,
        "next_offset": None,
        "next_playlist_offset": None,
    }


def search(handler, main):
    params = parse_qs(urlparse(handler.path).query)
    query = params.get("q", [""])[0].strip()
    limit_per_type = main._bounded_int(params.get("limit", [6])[0], default=6, minimum=1, maximum=100)
    offset = main._bounded_int(params.get("offset", [0])[0], default=0, minimum=0, maximum=299)
    collection = params.get("scope", [""])[0] == "collection"
    view = None if collection else params.get("view")
    mobile = view in (["tracks"], ["tracks_playlists"])
    api_limit = min(limit_per_type, 300 - offset)
    out = _empty_result(ok=True)
    if not query:
        handler._send_json(out)
        return

    backend = main.APP_INSTANCE.backend
    identity = main._tidal_library_cache_account_identity(backend)
    if identity == "logged-out":
        if mobile:
            handler._send_json({"error": "tidal_login_required"}, no_store=True, status=401)
            return
        out["ok"] = False
        handler._send_json(out)
        return
    scope = "collection" if collection else "catalog"

    if collection and is_current_account(main, backend, identity):
        main._sync_tidal_library_cache_account(backend)
    cache_key = f"search:{scope}:{identity}:{query.casefold()}:{api_limit}:{offset}"

    with main._playlist_cache_read(cache_key) as (cached, removed):
        if cached is not None:
            out = cached
        elif is_current_account(main, backend, identity):
            try:
                _fetch(main, backend, out, query, collection, offset, api_limit)
            except Exception as e:
                main.logger.warning("Search failed: %s", e)
                out["ok"] = False

            if out["ok"] and is_current_account(main, backend, identity):
                if not main.cache_set(cache_key, out, main.TTL_SEARCH, removed_playlists=removed):
                    handler._send_json({"error": "tidal_library_unavailable"}, no_store=True, status=503)
                    return

    # Both projections share one cache entry. Never clear rows in a shared reply
    # when the owner changes after lookup or publication.
    if mobile:
        result = {"ok": out["ok"], "tracks": out["tracks"]}
        if view == ["tracks_playlists"]:
            result["playlists"] = out["playlists"]
        send_detail(handler, main, backend, identity, result)
    elif is_current_account(main, backend, identity):
        handler._send_json(out)
    else:
        handler._send_json(_empty_result(ok=False))


def _fetch(main, backend, out, query, collection, offset, api_limit):
    words = main._tidal_search_words(query)
    session = getattr(backend, "session", None)
    if collection:
        playlists = main.cache_get("myplaylists")
        if playlists is None:
            playlists = backend.get_user_playlists(limit=300)
        rows = [main._tidal_search_playlist_row(backend, playlist) for playlist in playlists]
        matches = [
            row for row in main._tidal_search_unique(rows, words) if main._tidal_search_rank(row, words) < 2
        ]
        out["playlists"] = matches[offset : offset + api_limit]
        if offset + api_limit < min(300, len(matches)):
            out["next_offset"] = offset + api_limit
            out["next_playlist_offset"] = offset + api_limit
    else:
        if session is not None:
            raw = session.search(query, limit=api_limit, offset=offset)
        else:
            raw = backend.search_items(query)
        results = {}
        for kind in ("artists", "albums", "tracks", "playlists"):
            items = raw.get(kind) if isinstance(raw, dict) else getattr(raw, kind, None)
            if callable(items):
                items = items()
            results[kind] = list(items or [])[:api_limit]
        if offset + api_limit < 300:
            if any(len(page) == api_limit for page in results.values()):
                out["next_offset"] = offset + api_limit
            if len(results["playlists"]) == api_limit:
                out["next_playlist_offset"] = offset + api_limit

        for kind, items in results.items():
            out[kind] = main._tidal_search_dedupe(
                main._tidal_search_catalog_row(backend, kind, item) for item in items
            )
        if offset == 0 and isinstance(raw, dict) and raw.get("top_hit") is not None:
            out["top_hit"] = main._tidal_search_catalog_top_hit(backend, raw["top_hit"])
