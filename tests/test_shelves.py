"""Offline Session Host requests through the SDK against a synthetic transport."""
import json
from pathlib import Path
import sys
from threading import Event, Lock
from types import SimpleNamespace as NS
import unittest
from urllib.parse import urlsplit

import requests
import tidalapi

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from backend.tidal import TidalBackend
from session_library import SessionLibrary, PATH


def song(i):
    return {"type": "track", "item": {"id": i, "title": "Song", "streamReady": True}}


class Shelves(unittest.TestCase):
    def setUp(self):
        backend = TidalBackend.__new__(TidalBackend)
        session = backend.session = tidalapi.Session()
        session.request_session = self
        session.country_code = "TW"
        backend.user = session.user = tidalapi.LoggedInUser(session, 71)
        remote = NS(_epoch="e", _io=NS(backend=backend, _scope=NS(account="71", market="TW")))
        app = NS(backend=backend)
        main = NS(APP_INSTANCE=app, _tidal_library_account_marker=lambda: "a",
                  invalidate_deleted_playlist=lambda *args, **kwargs: None, cache_invalidate=lambda key: None)
        app.session_host = NS(main=main, remote=remote, stopping=Event(),
                              settings=NS(library=Lock(), authorized=lambda: True))
        self.library = SessionLibrary(app.session_host, None)
        self.calls, self.limits = [], []
        self.playlist = dict(uuid="p", numberOfTracks=2, numberOfVideos=0, title="List", type="USER",
                             creator={"id": 71}, duration=1, description="", image=None, squareImage=None,
                             promotedArtists=[], lastUpdated="2026-01-01T00:00:00Z")
        self.rows = {"favorites/tracks": [song(i) for i in range(1, 104)],
                     "favorites/albums": [{"item": {"id": 7, "streamReady": True}}],
                     "favorites/artists": [{"item": {"id": 8, "name": "Singer"}}],
                     "playlistsAndFavoritePlaylists": [{"playlist": self.playlist}],
                     "playlists/p/items": [song(5), song(5)]}
        self.change = lambda path, offset, reply: None

    def request(self, method, url, *, params, **kwargs):
        path = urlsplit(url).path.split("/", 2)[-1].removeprefix("users/71/")
        start = params.get("offset", 0)
        self.calls.append((method, path, start))
        self.limits.append(params.get("limit"))
        response = requests.Response()
        response.status_code = 200
        response.headers["etag"] = "v1"
        if method == "GET" and path in self.rows:
            values = self.rows[path]
            data = dict(offset=start, totalNumberOfItems=len(values), items=values[start:start+params["limit"]])
        elif path == "playlists/p":
            data = self.playlist
        elif (method, path) in (("DELETE", "favorites/tracks/5"), ("POST", "favorites/tracks"),
                                ("POST", "playlists/p/items/0")):
            data = {}
        else:
            raise AssertionError(path)
        self.change(path, start, data)
        response.status_code = data.pop("_status", 200)
        response.headers["etag"] = data.pop("_etag", "v1")
        response.json = lambda: data
        return response

    def post(self, **data):
        return self.library.handle(NS(command="POST", path=PATH, _authorized=lambda: True,
                                      read_object=lambda: {"owner": "e", "account": "a", **data}))

    def read(self, shelf, **fields):
        status, result = self.post(action="shelf", revision=self.library.revision, shelf=shelf, **fields)
        self.assertEqual(status, 200, result)
        self.assertFalse(result["collection_complete"])
        return result

    def test_sorting_does_not_change_queue_or_persisted_display_fields(self):
        gateway = self.library._gateway()
        self.rows["favorites/tracks"] = [song(5), song(6)]
        before = gateway.snapshot()
        self.rows["favorites/tracks"][0].update(created="2025-01-01T00:00:00Z")
        self.rows["favorites/tracks"][0]["item"]["album"] = {"title": "Spring"}
        self.rows["favorites/tracks"][1].update(created={"private": "bad"})
        self.rows["favorites/tracks"][1]["item"]["album"] = {"title": "https://example.invalid"}
        self.rows["favorites/albums"][0]["item"]["releaseDate"] = "2025-01-01"
        self.rows["playlistsAndFavoritePlaylists"][0].update(created="2025-02-01T00:00:00Z")
        self.assertEqual(gateway.snapshot().version, before.version)
        self.post(action="refresh")
        for display in (gateway.display, self.library.display):
            for fields in display.values():
                self.assertFalse(fields.keys() & {"added_at", "album", "release_date", "last_updated"},
                                 fields)

    def test_sort_fields_survive_shelf_and_full_reads_without_playlist_occurrence_dates(self):
        added = "2026-03-10T12:34:56.123+08:00"
        self.rows["favorites/tracks"] = [dict(song(5), created=added)]
        self.rows["favorites/tracks"][0]["item"]["album"] = {"id": 7, "title": "Spring"}
        self.rows["favorites/albums"][0].update(created=added)
        self.rows["favorites/albums"][0]["item"]["releaseDate"] = "2024-02-29"
        self.rows["favorites/artists"][0].update(created=added)
        self.rows["playlistsAndFavoritePlaylists"][0].update(created=added)
        self.playlist.update(created="2021-01-01T00:00:00Z")
        self.rows["playlists/p/items"][0].update(created="2022-01-01T00:00:00Z")
        shelves = {name: self.read(name)["collection"][name]
                   for name in ("tracks", "albums", "artists", "playlists")}
        self.assertEqual([offset for _, _, offset in self.calls], [0, 1, 0, 1, 0, 1, 0])
        full = self.post(action="refresh")[1]
        self.assertTrue(full["collection_complete"])
        for collection in (shelves, full["collection"]):
            for rows in collection.values():
                self.assertEqual(rows[0].get("added_at"), added)
            self.assertEqual(collection["tracks"][0]["album"], "Spring")
            self.assertEqual(collection["albums"][0]["release_date"], "2024-02-29")
            self.assertEqual(collection["playlists"][0]["last_updated"], "2026-01-01T00:00:00Z")
        for track in full["collection"]["playlists"][0]["tracks"]:
            self.assertNotIn("added_at", track)

    def test_invalid_or_omitted_sort_fields_do_not_revive_previous_values(self):
        favorite = self.rows["favorites/tracks"][0]
        favorite.update(created="2026-01-01T00:00:00Z")
        favorite["item"]["album"] = {"title": "Before"}
        album = self.rows["favorites/albums"][0]["item"]
        album["releaseDate"] = "2001-01-01"
        self.playlist.update(createdAt="2025-01-01T00:00:00Z")
        first = self.post(action="refresh")[1]["collection"]
        self.assertEqual(first["playlists"][0].get("added_at"), "2025-01-01T00:00:00Z")
        favorite.pop("created")
        favorite["item"]["album"]["title"] = "https://example.invalid"
        album["releaseDate"] = "2025-02-29"
        self.playlist.update(createdAt={"bad": True}, lastUpdated=None)
        for name, keys in (("tracks", ["album", "added_at"]), ("albums", ["release_date"]),
                           ("playlists", ["added_at", "last_updated"])):
            shelf = self.read(name)
            self.assertTrue(shelf["shelf_complete"])
            for key in keys:
                self.assertNotIn(key, shelf["collection"][name][0])
        self.playlist.update(created="2024-03-15T00:00:00Z")
        self.playlist.pop("createdAt")
        self.assertEqual(self.read("playlists")["collection"]["playlists"][0]["added_at"],
                         "2024-03-15T00:00:00Z")

    def test_readding_a_track_does_not_reuse_its_old_collection_date(self):
        self.rows["favorites/tracks"] = [dict(song(5), created="2020-01-01T00:00:00Z")]
        self.rows["favorites/artists"][0].update(created="2024-11-01T00:00:00Z")
        self.post(action="refresh")
        for favorite in (False, True):
            code, result = self.post(action="edit", type="track", id="5", favorite=favorite)
            self.assertEqual(code, 200, result)
        self.assertNotIn("added_at", result["collection"]["tracks"][0])
        self.assertEqual(result["collection"]["artists"][0]["added_at"], "2024-11-01T00:00:00Z")
        self.library.restore_login()
        self.assertNotIn("added_at", self.library._results()["collection"]["artists"][0])

    def test_playlist_edit_expires_the_previous_modified_date(self):
        self.rows["playlists/p/items"] = [song(5), song(6)]
        self.post(action="refresh")
        def edited(path, start, data):
            if path == "playlists/p" and ("POST", "playlists/p/items/0", 0) in self.calls:
                data["_etag"] = "v2"
        self.change = edited
        code, result = self.post(action="edit", type="playlist", key="p", op="move",
                                 position=1, to_position=2, revision=self.library.revision)
        self.assertEqual(code, 200, result)
        self.assertNotIn("last_updated", result["collection"]["playlists"][0])

    def test_followed_playlist_creation_is_not_the_collection_date(self):
        self.playlist.update(createdAt="2015-04-05T00:00:00Z", creator={"id": 72})
        self.assertNotIn("added_at", self.read("playlists")["collection"]["playlists"][0])
        self.assertNotIn("added_at", self.post(action="refresh")[1]["collection"]["playlists"][0])

    def test_favorite_shelves_ignore_missing_malformed_and_changing_totals(self):
        for shelf in ("tracks", "albums", "artists"):
            with self.subTest(shelf=shelf):
                self.calls.clear()
                def misreport(path, start, data):
                    if start == 0:
                        data.pop("totalNumberOfItems")
                    else:
                        data.update(totalNumberOfItems="wrong" if start < 103 else 0)
                self.change = misreport
                result = self.read(shelf)
                self.assertTrue(result["shelf_complete"], result.get("reason"))
                self.assertIsNone(result.get("reported_total"))
                expected = [row["id"] for row in result["collection"][shelf]]
                self.assertEqual(len(expected), len(self.rows["favorites/" + shelf]))
                self.assertEqual(self.library.favorite_ids()[shelf[:-1] + "_ids"], expected)
        self.assertFalse(self.library.favorite_ids()["collection_complete"])
        self.assertFalse(self.library._online_loaded)

    def test_failed_read_preserves_ids_and_confirmed_edits_win(self):
        self.rows["favorites/tracks"] = [song(5)]
        self.read("tracks")
        self.change = lambda path, start, data: data.update(offset=-1) if path == "favorites/tracks" else None
        self.assertFalse(self.read("tracks")["shelf_complete"])
        self.assertEqual(self.library.favorite_ids()["track_ids"], ["5"])
        self.change = lambda *args: None
        for favorite in (False, True):
            self.assertEqual(self.post(action="edit", type="track", id="5", favorite=favorite)[0], 200)
            self.assertEqual(self.library.favorite_ids()["track_ids"], ["5"] if favorite else [])

    def test_official_addition_retires_previous_negative_receipt(self):
        self.assertEqual(self.post(action="edit", type="track", id="5", favorite=False)[0], 200)
        self.read("tracks")
        ids = self.library.favorite_ids()
        self.assertIn("5", ids["track_ids"])
        self.assertNotIn({"type": "track", "id": "5"}, ids.get("known_absent", []))

    def test_favorites_ignore_overstated_counts_only_for_browsing(self):
        self.rows["favorites/tracks"] = [song(n) for n in range(1, 68)]
        self.change = lambda path, start, data: data.update(totalNumberOfItems=680, _etag="")
        result = self.read("tracks")
        self.assertTrue(result["shelf_complete"])
        self.assertEqual(len(result["collection"]["tracks"]), 67)
        self.assertEqual([offset for _, _, offset in self.calls], [0, 67])
        self.assertEqual(self.post(action="refresh")[1]["reason"], "incomplete_page")
        self.assertFalse(self.read("playlists")["shelf_complete"])

    def test_capped_pages_ignore_low_total_and_detect_duplicate(self):
        def cap(path, start, data):
            data.update(totalNumberOfItems=1, items=data["items"][:40])
        self.change = cap
        self.assertEqual(len(self.read("tracks")["collection"]["tracks"]), 103)
        self.assertEqual([offset for _, _, offset in self.calls], [0, 40, 80, 103])
        self.rows["favorites/tracks"][40] = song(5)
        self.assertFalse(self.read("tracks")["shelf_complete"])
        self.assertEqual(len(self.library.favorite_ids()["track_ids"]), 103)

    def test_verified_repeated_tail_is_an_end_but_drift_is_not(self):
        self.rows["favorites/tracks"] = [song(1), song(2)]
        for drift in (False, True):
            self.calls.clear()
            def suffix(path, start, data):
                if start:
                    data.update(items=[song(2)])
                elif drift and len(self.calls) > 1:
                    data.update(items=[song(3), song(2)])
            self.change = suffix
            result = self.read("tracks")
            self.assertEqual(result["shelf_complete"], not drift)
            self.assertEqual([offset for _, _, offset in self.calls], [0, 2, 0])
            self.assertEqual(self.library.favorite_ids()["track_ids"], ["1", "2"])

    def test_sync_membership_does_not_publish_a_snapshot_or_enable_playlist_browsing(self):
        self.library.status = "ready"
        self.library._confirmed = lambda view: True
        self.assertTrue(self.read("albums")["shelf_complete"])
        self.assertEqual(self.library.favorite_ids()["album_ids"], ["7"])
        self.assertFalse(self.library.online.albums)
        self.assertEqual(self.post(action="shelf", shelf="playlists", revision=0)[0], 409)
        self.library._confirmed = lambda view: False
        self.assertEqual(self.post(action="shelf", shelf="tracks", revision=0)[0], 409)
        self.assertTrue(all(path == "favorites/albums" for _, path, _ in self.calls))

    def test_provider_denial_never_returns_a_partial_collection(self):
        self.change = lambda path, start, data: data.update(_status=401) if start else None
        code, body = self.post(action="shelf", shelf="tracks", revision=0)
        self.assertEqual((code, body), (409, {"ok": False, "error": "unauthorized"}))

    def test_etag_change_keeps_only_previous_page(self):
        self.change = lambda path, start, data: data.update(_etag="v2") if start else None
        result = self.read("tracks")
        self.assertEqual(result["reason"], "revision_changed")
        self.assertFalse(result["shelf_complete"])
        self.assertEqual(len(result["collection"]["tracks"]), 100)

    def test_unversioned_short_pages_verified_at_actual_offsets_and_sizes(self):
        self.rows["favorites/tracks"] = [song(n) for n in range(1, 9)]
        def cap(path, start, data):
            data.update(_etag="", items=data["items"][:3])
        self.change = cap
        result = self.read("tracks")
        self.assertTrue(result["shelf_complete"])
        self.assertEqual([offset for _, _, offset in self.calls], [0, 3, 6, 8, 6, 3, 0])
        self.assertEqual(self.limits[-3:], [2, 3, 3])
        self.assertEqual(len(result["collection"]["tracks"]), 8)

    def test_unversioned_same_count_change_does_not_publish_a_complete_shelf(self):
        def swap(path, start, data):
            data.update(_etag="", items=data["items"][:40])
            if start == 40 and len(self.calls) > 3:
                data["items"][0] = song(900)
        self.change = swap
        result = self.read("tracks")
        self.assertFalse(result["shelf_complete"])
        self.assertEqual((result["reason"], result["page"]), ("revision_changed", 2))
        self.assertEqual(len(result["collection"]["tracks"]), 40)
        self.assertEqual(result["collection"]["tracks"][0]["id"], "1")
        self.assertEqual([offset for _, _, offset in self.calls], [0, 40, 80, 103, 80, 40])

    def test_transient_provider_failure_retries_only_bad_page(self):
        def fail(path, start, data):
            if start and len(self.calls) == 2:
                data["_status"] = 503
        self.change = fail
        self.assertTrue(self.read("tracks")["shelf_complete"])
        self.assertEqual([n for _, _, n in self.calls], [0, 100, 100, 103])

    def test_silent_cap_and_strict_refresh(self):
        self.change = lambda path, start, data: data.update(items=data["items"][:40])
        result = self.read("tracks")
        self.assertTrue(result["shelf_complete"])
        self.assertEqual([v["id"] for v in result["collection"]["tracks"]], list(map(str, range(1, 104))))
        self.assertEqual([n for _, _, n in self.calls], [0, 40, 80, 103])
        self.assertEqual(self.post(action="refresh")[1]["reason"], "incomplete_page")
        self.assertFalse(self.library.favorite_ids()["collection_complete"])

    def test_incomplete_page_keeps_prefix_other_shelves_work(self):
        self.change = lambda path, start, data: data.update(items=None) if start else None
        result = self.read("tracks")
        self.assertEqual((result["shelf_complete"], result["page"], result["reason"]), (False, 2, "incomplete_page"))
        self.assertEqual(len(result["collection"]["tracks"]), 100)
        self.assertLessEqual(len(self.calls), 3)
        self.assertEqual(self.read("albums")["collection"]["albums"][0]["id"], "7")
        self.assertEqual(self.read("artists")["collection"]["artists"][0]["id"], "8")
        self.assertTrue(self.library.can_start())

    def test_malformed_items_wrong_offset_and_repeated_rows_fail_closed(self):
        for bad in (dict(items={}), dict(offset=99), dict(items=[song(1)])):
            self.change = lambda path, start, data: data.update(bad) if start else None
            result = self.read("tracks")
            self.assertFalse(result["shelf_complete"])
            self.assertEqual(result["page"], 2)
            self.assertEqual(len(result["collection"]["tracks"]), 100)

    def test_no_private_error_and_no_false_empty(self):
        def fail(*args):
            raise RuntimeError("Private provider URL")
        self.change = fail
        result = self.read("artists")
        self.assertNotIn("Private", json.dumps(result))
        self.assertEqual((result["shelf_complete"], result["page"]), (False, 1))
        self.change = lambda *args: None
        self.rows["favorites/artists"].clear()
        self.assertTrue(self.read("artists")["shelf_complete"])

    def test_directory_then_detail_positions_and_scoped_delete(self):
        directory = self.read("playlists")
        self.assertEqual(self.calls, [("GET", "playlistsAndFavoritePlaylists", 0)])
        entry, = directory["collection"]["playlists"]
        self.assertNotIn("tracks", entry)
        self.assertEqual(entry["count"], 2)
        data = self.read("playlist", key=entry["key"])
        self.assertEqual(self.calls[-1], ("GET", "playlists/p/items", 0))
        detail, = data["collection"]["playlists"]
        self.assertEqual([(t["id"], t["position"]) for t in detail["tracks"]], [("5", 1), ("5", 2)])
        edit = dict(action="edit", type="playlist", key="p", op="delete", confirm=True,
                    revision=data["revision"])
        self.assertNotEqual(self.post(**edit, ticket="wrong")[0], 200)
        self.assertFalse(any(method == "DELETE" for method, *_ in self.calls))
        status, receipt = self.post(**edit, ticket=detail["ticket"])
        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt["removed_key"], "p")
        self.assertFalse(receipt["collection_complete"])
        self.assertEqual(self.calls[-1][:2], ("DELETE", "playlists/p"))

    def test_recheck_allows_new_manual_delete_only_after_fresh_verified_detail(self):
        self.read("playlists")
        old = self.read("playlist", key="p")["collection"]["playlists"][0]["ticket"]
        edit = dict(action="edit", type="playlist", key="p", op="delete", confirm=True)
        self.change = lambda path, start, data: data.update(_etag="v2")
        self.assertEqual(self.post(**edit, revision=0, ticket=old), (502, {"ok": False, "error": "playlist_changed"}))
        self.assertEqual(self.post(**edit, revision=0, ticket=old)[0], 409)
        self.assertNotEqual(self.post(**edit, revision=1, ticket=old)[0], 200)
        self.read("playlists")
        fresh = self.read("playlist", key="p")["collection"]["playlists"][0]["ticket"]
        self.assertEqual(self.post(**edit, revision=1, ticket=old)[0], 409)
        self.assertFalse(any(method != "GET" for method, *_ in self.calls))
        status, result = self.post(**edit, revision=1, ticket=fresh)
        self.assertEqual(status, 200, result)
        self.assertFalse(result["reason"])
        self.assertEqual(sum(method == "DELETE" for method, *_ in self.calls), 1)

    def test_changed_title_is_not_the_playlist_the_user_confirmed(self):
        for owned in (True, False):
            with self.subTest(owned=owned):
                self.calls.clear()
                self.playlist.update(title="Original", creator={"id": 71 if owned else 72})
                self.read("playlists")
                self.playlist["title"] = "Renamed"
                self.change = lambda path, start, data: data.update(_etag="v2")
                row = self.read("playlist", key="p")["collection"]["playlists"][0]
                edit = dict(op="delete", confirm=True) if owned else dict(op="unfollow")
                result = self.post(action="edit", type="playlist", key="p", revision=self.library.revision,
                                   ticket=row["ticket"], **edit)
                self.assertFalse(any(method != "GET" for method, *_ in self.calls))
                self.assertEqual(result, (502, {"ok": False, "error": "playlist_changed"}))

    def test_late_detail_cannot_replace_a_newer_request(self):
        self.read("playlists")
        def overlap(path, start, data):
            self.change = lambda *args: None
            self.newer = self.read("playlist", key="p")
        self.change = overlap
        code, result = self.post(action="shelf", shelf="playlist", key="p", revision=0)
        self.assertEqual((code, result.get("error")), (409, "stale_revision"))
        self.assertIn("ticket", self.newer["collection"]["playlists"][0])

    def test_failed_detail_retires_earlier_edit_ticket(self):
        self.read("playlists")
        ticket = self.read("playlist", key="p")["collection"]["playlists"][0]["ticket"]
        self.change = lambda path, start, data: data.update(items=[])
        self.assertFalse(self.read("playlist", key="p")["shelf_complete"])
        self.assertEqual(self.post(action="edit", type="playlist", key="p", op="delete",
                                   confirm=True, ticket=ticket, revision=0)[0], 409)
        self.assertFalse(any(method == "DELETE" for method, *_ in self.calls))

    def test_broken_detail_cannot_authorize_edit(self):
        self.read("playlists")
        self.change = lambda path, start, data: data.update(items=[])
        detail = self.read("playlist", key="p")
        self.assertFalse(detail["shelf_complete"])
        self.assertNotIn("ticket", detail["collection"]["playlists"][0])
        self.assertNotEqual(self.post(action="edit", type="playlist", key="p", op="delete",
                                      confirm=True, revision=detail["revision"])[0], 200)
        self.assertFalse(any(method == "DELETE" for method, *_ in self.calls))

    def test_stale_owner_and_concurrent_edits(self):
        self.assertEqual(self.post(action="shelf", shelf="tracks", revision=8)[0], 409)
        self.assertEqual(self.post(action="shelf", shelf="playlist", revision=0, key="unknown")[0], 409)
        self.assertEqual(self.calls, [])
        self.change = lambda *args: setattr(self.library, "revision", 1)
        self.assertEqual(self.post(action="shelf", shelf="albums", revision=0)[1].get("error"), "stale_revision")
        self.change = lambda *args: setattr(self.library.host.remote, "_epoch", "next")
        self.assertEqual(self.post(action="shelf", shelf="artists", revision=1)[1].get("error"), "account_changed")
