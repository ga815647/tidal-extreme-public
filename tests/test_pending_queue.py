"""Offline queue snapshots across a proposed host replacement."""
from pathlib import Path
import sys
from threading import Lock
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from session_http import _queue, _status
from session_queue import QueueDisplay, parse_selection


class PendingQueue(unittest.TestCase):
    def setUp(self):
        cache = NS(state_lock=Lock(), previous_audio=None, active_audio=None)
        self.display = QueueDisplay()
        self.remote = NS(host=True, _revoked=False, _epoch="host", _display=self.display,
                         _io=NS(authorized=lambda: True, cache=cache),
                         _control=NS(source_metadata=lambda: [], fetching_activity=lambda _: (None, None)))
        self.status = dict(tracks=[], occurrences=[], queue_index=-1, queue_version="guard",
                           pending=None, playback_target="host:9", phase="idle", shuffled=False,
                           repeat="off", error=None)
        self.queue = None

    def stage(self, version=2, request=9):
        with patch("session_queue.shuffle_order", return_value=[1, 2, 0]):
            selection = parse_selection(dict(context_type="album", context_id="new", start_index=1,
                                             shuffle=True, tracks=[dict(id=3, title="First"),
                                                                   dict(id=5, playable=False),
                                                                   dict(id=3, title=f"Second {request}")]))
        pending = dict(version=version, cursor=1, track_id=3, occurrence=2,
                       request_id=request, stage="downloading", autoplay=True)
        self.status["pending"] = pending
        self.display.accepted("replace", (), dict(queue=self.queue, pending=pending), selection=selection)

    def existing(self):
        self.queue = dict(version=1, visible_order=[0])
        self.display.version = 1
        self.display.context = dict(context_type="album", context_id="old")
        self.display.rows = [dict(id="3", title="Old")]
        self.display.sync(dict(queue=self.queue, pending=None))
        self.status.update(tracks=["3"], occurrences=[1], queue_index=0)

    def test_empty_queue_shows_visible_occurrences_only_on_queue_read(self):
        before = _queue(self.remote, self.status)
        self.stage()
        for stage in ("downloading", "decoding", "loading"):
            self.status["pending"]["stage"] = stage
            body = _queue(self.remote, self.status)
            preview = body.pop("pending_queue")
            self.assertEqual(body, before)
            self.assertEqual((preview["target"], preview["queue_index"], preview["queue_length"]),
                             ("host:9", 1, 3))
            self.assertEqual([(r["title"], r["occurrence"]) for r in preview["tracks"]],
                             [("", 1), ("Second 9", 2), ("First", 1)])
            self.assertFalse(preview["tracks"][0]["playable"])
            status = _status(self.remote, self.status)
            self.assertEqual(status["pending"]["title"], "Second 9")
            self.assertNotIn("pending_queue", status)
            self.assertEqual(status["queue_length"], 0)

    def test_newest_request_cancellation_and_commit_leave_original_contract_intact(self):
        self.existing()
        before = _queue(self.remote, self.status)
        self.stage()
        self.stage(3, 10)
        body = _queue(self.remote, self.status)
        preview = body.pop("pending_queue")
        self.assertEqual(body, before)
        self.assertEqual(preview["tracks"][1]["title"], "Second 10")
        self.assertEqual(preview["target"], "host:10")
        self.display.sync(dict(queue=self.queue, pending=None))
        self.status["pending"] = None
        self.assertEqual(_queue(self.remote, self.status), before)
        self.stage(4, 11)
        tracks = _queue(self.remote, self.status)["pending_queue"]["tracks"]
        self.display.sync(dict(queue=dict(version=4, visible_order=[1, 2, 0]), pending=None))
        self.status.update(tracks=["5", "3", "3"], occurrences=[1, 2, 1], queue_index=1, pending=None)
        committed = _queue(self.remote, self.status)
        self.assertNotIn("pending_queue", committed)
        self.assertEqual(committed["tracks"], tracks)
        self.assertEqual(committed["context_id"], "new")
        self.assertFalse(committed["restore_supported"])

    def test_only_authorized_host_and_matching_proposal_get_a_preview(self):
        self.existing()
        self.stage()
        for change in (dict(version=1), dict(cursor=3), dict(track_id=5), dict(occurrence=1)):
            with patch.dict(self.status["pending"], change):
                self.assertNotIn("pending_queue", _queue(self.remote, self.status))
        for obj, field, value in ((self.remote, "host", False), (self.remote, "_revoked", True),
                                  (self.remote._io, "authorized", lambda: False)):
            with patch.object(obj, field, value):
                self.assertNotIn("pending_queue", _queue(self.remote, self.status))
        self.display.staged = None
        self.status["pending"].update(version=1, cursor=0, occurrence=1)
        self.assertNotIn("pending_queue", _queue(self.remote, self.status))
