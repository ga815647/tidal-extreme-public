"""用合成狀態測試試播判定。"""

from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler
from io import StringIO
import json
from pathlib import Path
import runpy
import shutil
from socketserver import TCPServer
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("verify_playback.py")


def status(frames):
    return {
        "playing": True, "session_host": True, "current_track_valid": True, "source": "tidal",
        "playback_state": "playing", "playback_target": "private-target", "title": "private-title",
        "output_selected": True, "alsa_driver": "alsa_mmap", "alsa_device": "hw:2,0",
        "output_sample_rate": 44100, "output_bit_depth": 16, "output_channels": 2,
        "tidal_source_quality": {"codec": "FLAC", "sample_rate": 44100, "bit_depth": 16},
        "prepared_output": {"actual": "source-pages", "generation": 1, "completion_known": True,
                            "completed_frames": frames},
    }


class StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        body = self.server.samples.pop(0) if self.server.samples else None
        self.send_response(200 if body else 403)
        self.end_headers()
        self.wfile.write(json.dumps(body or "private-error").encode())

    def log_message(self, *args):
        pass


class PlaybackTests(unittest.TestCase):
    def check_status(self, samples, expected, code=1):
        with TCPServer(("127.0.0.1", 0), StatusHandler) as server:
            server.paths, server.samples = [], samples
            worker = Thread(target=server.serve_forever, args=(0.01,))
            worker.start()
            argv = [str(SCRIPT), "--device", "hw:2,0", "--port", str(server.server_address[1])]
            stdout, stderr = StringIO(), StringIO()
            try:
                with (patch.object(sys, "argv", argv), patch("time.sleep"),
                      redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as result):
                    runpy.run_path(str(SCRIPT), run_name="__main__")
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual((result.exception.code, stdout.getvalue(), stderr.getvalue()), (code, expected + "\n", ""))
        self.assertEqual(server.paths, ["/status"] * 3)

    def test_pass_two_windows_without_optional_dac_proof(self):
        self.check_status([status(1), status(2), status(3)], "PASS advancing", 0)

    def test_each_window_must_advance(self):
        for frames in ((1, 1, 3), (1, 3, 3)):
            with self.subTest(frames=frames):
                self.check_status([status(n) for n in frames], "CHECK stalled")

    def test_changes_and_incomplete_selection_block_pass(self):
        for change, reason in [
            ({"alsa_device": "hw:9,0"}, "device_mismatch"),
            ({"playback_target": "private-other"}, "target_changed"),
            ({"pending": {"title": "private"}}, "selection_pending"),
            ({"playback_state": "idle"}, "session_unconfirmed"),
            ({"failed_selection": {"reason": "private"}}, "selection_error"),
            ({"prepared_output": {**status(3)["prepared_output"], "completion_known": False}}, "completion_unknown"),
        ]:
            with self.subTest(reason=reason):
                self.check_status([status(1), status(2), {**status(3), **change}], "CHECK " + reason)

    def test_require_native_flac(self):
        for change, reason in [({"codec": "ALAC"}, "flac_required"),
                               ({"sample_rate": 48000}, "native_lossless_unconfirmed")]:
            samples = [status(n) for n in (1, 2, 3)]
            for sample in samples:
                sample["tidal_source_quality"].update(change)
            with self.subTest(reason=reason):
                self.check_status(samples, "CHECK " + reason)

    def test_access_denied_is_not_playback_evidence(self):
        self.check_status([status(1), None, status(3)], "CHECK sample_unavailable")

    def test_incomplete_checkout_does_not_print_local_paths(self):
        with TemporaryDirectory() as work:
            tools = Path(work) / "tools"
            tools.mkdir()
            script = shutil.copy(SCRIPT, tools)
            run = subprocess.run([sys.executable, "-IB", script, "--device", "hw:2,0"],
                                 capture_output=True, text=True)
            self.assertEqual((run.returncode, run.stdout, run.stderr), (1, "CHECK helper_unavailable\n", ""))

    def test_invalid_arguments_never_echo_input(self):
        for args in ([], ["--device", "private"], ["--device", "hw:2,0", "--host", "private"],
                     ["--device", "hw:2,0", "--port", "0"], ["--device", "hw:2,0", "--private"]):
            with self.subTest(args=args):
                run = subprocess.run([sys.executable, "-IB", SCRIPT, *args], capture_output=True, text=True)
                self.assertEqual((run.returncode, run.stdout, run.stderr), (2, "", "CHECK invalid_arguments\n"))


if __name__ == "__main__":
    unittest.main()
