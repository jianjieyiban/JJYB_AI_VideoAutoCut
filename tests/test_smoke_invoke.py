import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'smoke_invoke.py'
spec = importlib.util.spec_from_file_location('smoke_invoke', SCRIPT)
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.exe = self.root / 'plugin.exe'
        self.exe.touch()
        self.video = self.root / 'input.mp4'
        self.video.write_bytes(b'input')
        legacy_temp = patch.object(smoke, 'TMP', self.root / 'legacy', create=True)
        legacy_temp.start()
        self.addCleanup(legacy_temp.stop)
        self.frames = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'invoke'},
        ]
        self.good = [
            {'jsonrpc': '2.0', 'id': 1, 'result': {}},
            {'jsonrpc': '2.0', 'id': 2, 'result': {'success': True, 'data': {}}},
        ]
        self.stdout = io.StringIO()
        self.output = contextlib.redirect_stdout(self.stdout)
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def run_transport(self, responses, rc=0, timeout=False):
        paths = []

        def child(*args, **kwargs):
            paths.append(Path(kwargs['stdin'].name))
            if timeout:
                raise subprocess.TimeoutExpired(args[0], 1)
            kwargs['stdout'].write(('\n'.join(json.dumps(f) for f in responses)).encode())
            return subprocess.CompletedProcess(args[0], rc)

        with patch.object(smoke.subprocess, 'run', side_effect=child):
            result = smoke.run_frames(self.exe, self.frames, 1, 'test')
        return result, paths

    def test_transport_rejects_missing_mismatched_duplicate_and_error_responses(self):
        invalid = [[], self.good[:1],
                   [self.good[0], dict(self.good[1], id=3)],
                   [self.good[0], dict(self.good[1], id=True)],
                   self.good + [self.good[1]],
                   [dict(self.good[0], error={}), self.good[1]],
                   [self.good[0], {'jsonrpc': '2.0', 'id': 2, 'error': {'message': 'business failure'}}],
                   [self.good[0], dict(self.good[1], result={'success': False})],
                   [self.good[0], {'jsonrpc': '2.0', 'id': 2}],
                   [dict(self.good[0], jsonrpc='1.0'), self.good[1]],
                   self.good + [{'jsonrpc': '2.0', 'id': 'host', 'method': 'sampling/createMessage'}]]
        for responses in invalid:
            with self.subTest(responses=responses), self.assertRaises(RuntimeError):
                self.run_transport(responses)

    def test_transport_rejects_nonzero_exit_and_timeout(self):
        with self.assertRaises(RuntimeError):
            self.run_transport(self.good, rc=7)
        with self.assertRaises(RuntimeError):
            self.run_transport(self.good, timeout=True)

    def test_transport_uses_system_temp_and_removes_requests(self):
        result, paths = self.run_transport(self.good)
        self.assertEqual(result[2], self.good[1])
        self.assertTrue(paths)
        for path in paths:
            self.assertTrue(path.is_relative_to(Path(tempfile.gettempdir())))
            self.assertFalse(path.exists())

    def run_main(self, data, create=None):
        def invoke(*args):
            if create:
                create()
            return {1: self.good[0], 2: dict(self.good[1], result={'success': True, 'data': data})}

        # File reads are forbidden here: no implicit personal configuration access.
        with patch.object(sys, 'argv', ['smoke_invoke.py', str(self.exe), str(self.video), '1']), \
                patch.object(smoke, 'run_frames', side_effect=invoke), \
                patch.object(Path, 'read_text', side_effect=AssertionError('implicit config read')):
            return smoke.main()

    def test_main_rejects_input_fallback_missing_empty_and_stale_output(self):
        output = self.root / 'output.mp4'
        output.write_bytes(b'old')
        os.utime(output, (1, 1))
        for data in ({'video_path': str(self.video)},
                     {'output_video': str(self.video)},
                     {'output_video': str(self.root / 'missing.mp4')},
                     {'output_video': str(output)}):
            with self.subTest(data=data):
                self.assertEqual(self.run_main(data), 1)
        self.assertEqual(self.run_main({'output_video': str(output)}, lambda: output.write_bytes(b'')), 1)

    def test_main_accepts_only_fresh_nonempty_output_without_reading_keys(self):
        output = self.root / 'output.mp4'
        started_ns = 1_700_000_000_000_000_000

        def create_output():
            self.assertFalse(output.exists())
            output.write_bytes(b'new video')
            os.utime(output, ns=(started_ns + 1_000_000_000,) * 2)

        with patch.object(smoke.time, 'time_ns', return_value=started_ns):
            result = self.run_main({'output_video': str(output)}, create_output)
        self.assertEqual(result, 0, self.stdout.getvalue())

    def test_main_rejects_unchanged_output_even_at_recent_timestamp(self):
        output = self.root / 'output.mp4'
        started_ns = 1_700_000_000_000_000_000
        output.write_bytes(b'old video')
        os.utime(output, ns=(started_ns - 1_000_000_000,) * 2)
        with patch.object(smoke.time, 'time_ns', return_value=started_ns):
            self.assertEqual(self.run_main({'output_video': str(output)}), 1)

    def test_main_rejects_business_error_and_missing_input(self):
        error = {1: self.good[0], 2: {'jsonrpc': '2.0', 'id': 2, 'error': {'message': 'failed'}}}
        with patch.object(sys, 'argv', ['smoke_invoke.py', str(self.exe), str(self.video)]), \
                patch.object(smoke, 'run_frames', return_value=error), \
                patch.object(Path, 'read_text', side_effect=AssertionError('implicit config read')):
            self.assertEqual(smoke.main(), 1)
        self.video.unlink()
        with patch.object(sys, 'argv', ['smoke_invoke.py', str(self.exe), str(self.video)]):
            self.assertEqual(smoke.main(), 1)


if __name__ == '__main__':
    unittest.main()
