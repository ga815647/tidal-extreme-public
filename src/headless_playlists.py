"""Legacy playlist operations outside the active session's library API."""

import threading
import time


def find_duplicates(handler, main):
    """Fetch durations only for playlists with the same name and track count."""
    main._sync_tidal_library_cache_account(main.APP_INSTANCE.backend)
    playlists = main.cache_get("myplaylists")
    if not playlists:
        handler._send_json(
            {
                "error": "playlists_not_loaded",
                "message": "Open My Playlists first so the list loads, then retry.",
            }
        )
        return

    # Group by name, then by track count
    from collections import defaultdict

    by_name = defaultdict(list)
    for pl in playlists:
        by_name[pl["name"].strip()].append(pl)

    # Collect candidate groups: same name, same num_tracks, 2+ playlists
    candidates = []
    for name, group in by_name.items():
        by_count = defaultdict(list)
        for pl in group:
            by_count[int(pl.get("num_tracks", 0))].append(pl)
        for count, pls in by_count.items():
            if len(pls) >= 2:
                candidates.append(pls)

    if not candidates:
        handler._send_json({"groups": [], "total_to_delete": 0})
        return

    duration_results = _durations(main, candidates)
    result_groups = _duplicate_groups(candidates, duration_results)
    total_to_delete = sum(len(g["delete"]) for g in result_groups)
    main.logger.info("find_duplicates: %d groups, %d to delete", len(result_groups), total_to_delete)
    handler._send_json({"groups": result_groups, "total_to_delete": total_to_delete})


def _durations(main, candidates):
    backend = main.APP_INSTANCE.backend
    duration_results = {}
    dur_lock = threading.Lock()

    def _fetch_duration(pl_id):
        try:
            pl_obj = backend.session.playlist(pl_id)
            tracks = pl_obj.items()
            total = sum(int(getattr(t, "duration", 0) or 0) for t in tracks)
            with dur_lock:
                duration_results[pl_id] = total
        except Exception as e:
            main.logger.warning("duration fetch failed for %s: %s", pl_id, e)
            with dur_lock:
                duration_results[pl_id] = None

    threads = []
    for group in candidates:
        for pl in group:
            t = threading.Thread(target=_fetch_duration, args=(pl["id"],), daemon=True)
            threads.append(t)
    # Stagger starts to avoid overwhelming DNS with parallel requests
    for i, t in enumerate(threads):
        t.start()
        if i % 4 == 3:
            time.sleep(0.1)
    for t in threads:
        t.join(timeout=30)
    return duration_results


def _duplicate_groups(candidates, duration_results):
    # Resolve each candidate group: find duplicates within +/-30s
    result_groups = []
    for group in candidates:
        # Attach durations
        for pl in group:
            pl["duration"] = duration_results.get(pl["id"])

        # Remove playlists where duration fetch failed
        valid = [pl for pl in group if pl["duration"] is not None]
        if len(valid) < 2:
            continue

        # Sort by duration descending (keep longest)
        valid.sort(key=lambda p: p["duration"], reverse=True)

        # Find pairs within 30s of each other
        to_keep = []
        to_delete = []
        used = set()
        for i in range(len(valid)):
            if i in used:
                continue
            keep = valid[i]
            dupes = []
            for j in range(i + 1, len(valid)):
                if j in used:
                    continue
                if abs(valid[j]["duration"] - keep["duration"]) <= 30:
                    dupes.append(valid[j])
                    used.add(j)
            if dupes:
                used.add(i)
                to_keep.append(keep)
                to_delete.extend(dupes)

        if to_delete:
            result_groups.append({"name": valid[0]["name"], "keep": to_keep, "delete": to_delete})
    return result_groups


def handle_post(handler, main, payload):
    path = handler.path
    if path == "/tidal/playlist/create_from_queue":
        _create_with_tracks(handler, main, payload, from_queue=True)
    elif path == "/tidal/playlist/create":
        _create(handler, main, payload)
    elif path in ("/tidal/playlist/add_tracks", "/tidal/playlist/remove_tracks"):
        _change_tracks(handler, main, payload, add=path == "/tidal/playlist/add_tracks")
    elif path == "/tidal/playlist/rename":
        _rename(handler, main, payload)
    elif path == "/tidal/playlist/remove_favorite":
        _remove_favorite(handler, main, payload)
    elif path == "/tidal/playlist/delete":
        _delete(handler, main, payload)
    elif path == "/tidal/playlist/create_from_tracks":
        _create_with_tracks(handler, main, payload, from_queue=False)
    elif path == "/tidal/playlists/delete_duplicates":
        _delete_duplicates(handler, main, payload)
    else:
        return False
    return True


def _create_with_tracks(handler, main, payload, *, from_queue):
    name = payload.get("name", "").strip()
    if not from_queue:
        track_ids = payload.get("track_ids", [])
    if not name:
        handler._send_json({"error": "name required"})
        return
    try:
        user = main.APP_INSTANCE.backend.session.user
        pl = user.create_playlist(name, "Created by TIDAL Extreme")
        main.cache_invalidate("myplaylists")
        if from_queue:
            track_ids = main.PLAY_QUEUE
        ids = [int(tid) for tid in track_ids if tid]
        if ids:
            pl.add(ids)
        message = (
            "Playlist created: %s (%d tracks)"
            if from_queue
            else "Playlist created from tracks: %s (%d tracks)"
        )
        main.logger.info(message, name, len(ids))
        handler._send_json({"result": "ok", "name": name, "id": str(pl.id)})
    except Exception as e:
        main.logger.warning(
            "create_playlist failed: %s" if from_queue else "create_playlist_from_tracks failed: %s", e
        )
        handler._send_json({"error": str(e)})


def _create(handler, main, payload):
    name = str(payload.get("name", "") or "").strip()
    description = str(payload.get("description", "") or "")
    if not name:
        handler._send_json({"ok": False, "error": "playlist name required"}, no_store=True)
        return
    try:
        backend = main.APP_INSTANCE.backend
        if not backend or not getattr(backend, "session", None) or not getattr(backend.session, "user", None):
            handler._send_json({"ok": False, "error": "TIDAL is not logged in"}, no_store=True)
            return
        pl = backend.create_cloud_playlist(name, description)
        if not pl:
            handler._send_json({"ok": False, "error": "TIDAL playlist creation failed"}, no_store=True)
            return
        pid = str(getattr(pl, "id", "") or "")
        pname = str(getattr(pl, "name", "") or name)
        main.cache_invalidate("myplaylists")
        handler._send_json(
            {"ok": True, "playlist": {"id": pid, "name": pname}, "id": pid, "name": pname}, no_store=True
        )
    except Exception as e:
        main.logger.warning("playlist/create failed: %s", e)
        handler._send_json({"ok": False, "error": str(e)}, no_store=True)


def _change_tracks(handler, main, payload, *, add):
    playlist_id = str(payload.get("playlist_id", "") or "").strip()
    raw_track_ids = payload.get("track_ids", [])
    if not playlist_id:
        handler._send_json({"ok": False, "error": "playlist id required"}, no_store=True)
        return
    if not isinstance(raw_track_ids, list):
        raw_track_ids = [raw_track_ids]
    track_ids = [str(tid).strip() for tid in raw_track_ids if str(tid or "").strip()]
    if not track_ids:
        handler._send_json({"ok": False, "error": "no valid TIDAL track ids"}, no_store=True)
        return
    try:
        backend = main.APP_INSTANCE.backend
        if not backend or not getattr(backend, "session", None) or not getattr(backend.session, "user", None):
            handler._send_json({"ok": False, "error": "TIDAL is not logged in"}, no_store=True)
            return
        if add:
            result = backend.add_tracks_to_cloud_playlist(playlist_id, track_ids, dedupe=True, batch_size=100)
        elif "item_index" in payload or "playlist_revision" in payload:
            index = payload.get("item_index")
            revision = payload.get("playlist_revision")
            if (
                type(index) is not int
                or not 0 <= index < main._STREAMING_PLAYLIST_MAX_TRACKS
                or not isinstance(revision, str)
                or not revision
                or len(track_ids) != 1
            ):
                handler._send_json({"ok": False, "error": "Invalid TIDAL playlist occurrence"}, no_store=True)
                return
            result = backend.remove_playlist_track_occurrence(playlist_id, track_ids[0], index, revision)
        else:
            result = backend.remove_tracks_from_cloud_playlist(playlist_id, track_ids)
        if not result or not result.get("ok"):
            error = (result or {}).get("error") or (
                "TIDAL add to playlist failed" if add else "TIDAL remove from playlist failed"
            )
            main.logger.warning(
                "playlist/add_tracks helper failed: playlist_id=%s requested=%d error=%s"
                if add
                else "playlist/remove_tracks helper failed: playlist_id=%s requested=%d error=%s",
                playlist_id,
                len(track_ids),
                error,
            )
            failure = {"ok": False, "error": error}
            if not add and (result or {}).get("error_code") == "playlist_changed":
                main.cache_invalidate("playlist:" + playlist_id)
                failure["error_code"] = "playlist_changed"
            handler._send_json(failure, no_store=True)
            return
        main.cache_invalidate("myplaylists")
        main.cache_invalidate("playlist:" + playlist_id)
        field = "added" if add else "removed"
        count = int(result.get(field) or 0)
        handler._send_json(
            {
                "ok": True,
                "playlist_id": str(result.get("playlist_id") or playlist_id),
                "requested": int(result.get("requested") or len(track_ids)),
                "items_" + field: count,
                field: count,
                "skipped_invalid": int(result.get("skipped_invalid") or 0),
            },
            no_store=True,
        )
    except Exception as e:
        main.logger.warning(
            "playlist/add_tracks failed: %s" if add else "playlist/remove_tracks failed: %s", e
        )
        handler._send_json({"ok": False, "error": str(e)}, no_store=True)


def _rename(handler, main, payload):
    playlist_id = str(payload.get("playlist_id", "") or "").strip()
    name = str(payload.get("name", "") or "").strip()
    if not playlist_id:
        handler._send_json(
            {"ok": False, "error": "playlist id required"},
            no_store=True,
        )
        return
    if not name:
        handler._send_json(
            {"ok": False, "error": "playlist name required"},
            no_store=True,
        )
        return
    try:
        backend = main.APP_INSTANCE.backend
        if not backend or not getattr(backend, "session", None) or not getattr(backend.session, "user", None):
            handler._send_json(
                {"ok": False, "error": "TIDAL is not logged in"},
                no_store=True,
            )
            return
        result = backend.rename_cloud_playlist(playlist_id, name)
        if not result or not result.get("ok"):
            error = (result or {}).get("error") or "TIDAL playlist rename failed"
            handler._send_json(
                {"ok": False, "error": error},
                no_store=True,
            )
            return
        renamed_name = str(result.get("name") or name)
        main.cache_invalidate("myplaylists")
        main.cache_invalidate("playlist:" + playlist_id)
        handler._send_json(
            {
                "ok": True,
                "playlist_id": playlist_id,
                "name": renamed_name,
            },
            no_store=True,
        )
    except Exception as e:
        main.logger.warning("playlist/rename failed: %s", e)
        handler._send_json(
            {"ok": False, "error": str(e)},
            no_store=True,
        )


def _remove_favorite(handler, main, payload):
    playlist_id = str(payload.get("playlist_id") or "").strip()
    from uuid import UUID

    try:
        if str(UUID(playlist_id)) != playlist_id.lower():
            raise ValueError("Noncanonical playlist ID")
    except ValueError:
        handler._send_json({"ok": False, "error": "Invalid TIDAL playlist ID"}, status=400, no_store=True)
        return
    backend = main.APP_INSTANCE.backend if main.APP_INSTANCE else None
    session = getattr(backend, "session", None)
    user = getattr(session, "user", None)
    user_id = str(getattr(user, "id", "") or "").strip()
    identity = main._tidal_library_cache_account_identity(backend)
    marker = main._tidal_library_account_marker(identity)
    if (
        not user_id
        or identity != "user:" + user_id
        or not marker
        or not getattr(session, "access_token", None)
        or payload.get("library_account") != marker
        or getattr(session, "user", None) is not user
    ):
        handler._send_json(
            {"ok": False, "error": "TIDAL account changed; reopen My Playlists"}, status=409, no_store=True
        )
        return
    favorites = getattr(user, "favorites", None)
    remove = getattr(favorites, "remove_playlist", None)
    try:
        if not callable(remove) or remove(playlist_id) is not True:
            raise RuntimeError("TIDAL did not confirm playlist removal")
    except Exception:
        main.logger.warning("TIDAL favorite playlist removal failed for %s", playlist_id, exc_info=True)
        handler._send_json(
            {"ok": False, "error": "Could not remove playlist from Collection"}, status=502, no_store=True
        )
        return
    if identity == main._tidal_library_cache_account_identity(backend):
        main.cache_invalidate("myplaylists")
    handler._send_json({"ok": True, "playlist_id": playlist_id}, no_store=True)


def _delete(handler, main, payload):
    playlist_id = str(payload.get("playlist_id", "") or "").strip()
    if not playlist_id:
        handler._send_json({"ok": False, "error": "playlist id required"}, no_store=True)
        return
    try:
        backend = main.APP_INSTANCE.backend
        if not backend or not getattr(backend, "session", None) or not getattr(backend.session, "user", None):
            handler._send_json({"ok": False, "error": "TIDAL is not logged in"}, no_store=True)
            return
        result = backend.delete_cloud_playlist(playlist_id)
        if not result or result.get("ok") is not True:
            error = (result or {}).get("error") or "TIDAL playlist delete failed"
            handler._send_json(
                {
                    "ok": False,
                    "error": error,
                },
                no_store=True,
            )
            return
        main.cache_invalidate("myplaylists")
        main.cache_invalidate("playlist:" + playlist_id)
        handler._send_json({"ok": True, "playlist_id": playlist_id}, no_store=True)
    except Exception as e:
        main.logger.warning("playlist/delete failed: %s", e)
        handler._send_json({"ok": False, "error": str(e)}, no_store=True)


def _delete_duplicates(handler, main, payload):
    ids = payload.get("ids", [])
    backend = main.APP_INSTANCE.backend
    deleted = []
    failed = []
    for pid in ids:
        try:
            result = backend.delete_cloud_playlist(pid)
            # pl.delete() returns None on some tidalapi versions even on success.
            # Treat None return as success -- no exception means the delete worked.
            if result.get("ok") or result.get("playlist_id") is not None:
                deleted.append(pid)
                main.logger.info("Deleted duplicate playlist: %s", pid)
            else:
                # Retry once directly via session if resolve failed
                try:
                    pl = backend.session.playlist(pid)
                    if pl and hasattr(pl, "delete"):
                        pl.delete()
                        deleted.append(pid)
                        main.logger.info("Deleted duplicate playlist (retry): %s", pid)
                    else:
                        failed.append(pid)
                        main.logger.warning("Failed to delete playlist %s", pid)
                except Exception as re:
                    failed.append(pid)
                    main.logger.warning("delete retry failed %s: %s", pid, re)
            # Small delay to avoid Tidal API rate limiting
            time.sleep(0.3)
        except Exception as e:
            failed.append(pid)
            main.logger.warning("delete_cloud_playlist error %s: %s", pid, e)
    if deleted:
        main.cache_invalidate("myplaylists")
    handler._send_json({"deleted": deleted, "failed": failed})
