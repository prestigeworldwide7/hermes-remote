"""Offline local privacy checks: fixture files only; no desktop or network I/O."""
import contextlib
import io
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import handoff
import viewport


class CaptureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # Redirect old and new implementations alike; never use actual capture state.
        for p in (patch.object(viewport, '_TMPDIR', self.root / 'legacy', create=True),
                  patch.object(tempfile, 'tempdir', str(self.root))):
            p.start()
            self.addCleanup(p.stop)
        self.view = viewport.Viewport(100, 50, 2)

    def test_partial_native_capture_is_private_and_cleaned_on_timeout(self):
        modes = []

        def fail(cmd, **kwargs):
            target = Path(cmd[-1])
            self.assertIn(self.root, target.parents)
            modes.append(stat.S_IMODE(target.parent.stat().st_mode))
            target.write_bytes(b'fixture')
            raise subprocess.TimeoutExpired(cmd, 20)

        with patch.object(viewport.subprocess, 'run', side_effect=fail):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.view.capture_full()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(modes, [0o700])

    def synthetic_run(self, cmd, **kwargs):
        target = Path(cmd[-1])
        self.assertIn(self.root, target.parents)
        self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
        # Only synthetic header geometry is needed; no real screen pixels exist here.
        header = bytes.fromhex('89504e470d0a1a0a0000000d49484452000000c800000064')
        target.write_bytes(header if cmd[0] == 'screencapture' else b'fixture')

    def test_geometry_matches_native_crop_at_edge_without_expanding(self):
        with patch.object(viewport.subprocess, 'run', side_effect=self.synthetic_run) as run:
            data, meta = self.view.capture_region(98.5, 49, 5, 1)
        self.assertEqual(data, b'fixture')
        self.assertEqual((meta['region_w'], meta['region_h']), (1.5, 1))
        cmd = run.call_args_list[1].args[0]
        self.assertEqual(cmd[1:7], ['-c', '2', '3', '--cropOffset', '98', '197'])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_or_empty_region_never_captures(self):
        with patch.object(viewport.subprocess, 'run', side_effect=self.synthetic_run) as run:
            for args in [(float('nan'), 0, 1, 1), (1, 0, float('inf'), 1),
                         (1, 0, 0, 1), (-5, 0, 3, 1), (100, 0, 1, 1)]:
                with self.subTest(region=args), self.assertRaises(ValueError):
                    self.view.capture_region(*args)
            run.assert_not_called()


    def test_default_viewport_uses_main_display_geometry_without_capture(self):
        with patch.object(viewport, '_main_geometry', create=True, return_value=(100, 50, 2)), \
             patch.object(viewport.subprocess, 'run', side_effect=self.synthetic_run):
            view = viewport.Viewport()
            self.assertEqual((view.screen_w, view.screen_h, view.scale), (100, 50, 2))
            _, meta = view.capture_full()
            self.assertEqual((meta['region_w'], meta['region_h']), (100, 50))

    def test_invalid_output_limits_fail_before_capture(self):
        with patch.object(viewport.subprocess, 'run', side_effect=self.synthetic_run) as run:
            for opts in ({'out_width': 0}, {'out_width': 4001}, {'quality': 101}):
                with self.subTest(opts=opts), self.assertRaises(ValueError):
                    self.view.capture_full(**opts)
            self.assertEqual(run.call_count, 0)

    def test_converter_failure_cleans_all_request_artifacts(self):
        def fail(cmd, **kwargs):
            self.synthetic_run(cmd, **kwargs)
            if cmd[0] == 'sips' and '-Z' in cmd:
                Path(cmd[-1]).with_suffix('.partial').write_bytes(b'fixture')
                raise subprocess.CalledProcessError(1, cmd)
        with patch.object(viewport.subprocess, 'run', side_effect=fail):
            with self.assertRaises(subprocess.CalledProcessError):
                self.view.capture_full()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_mismatched_native_geometry_is_not_served(self):
        with patch.object(viewport.subprocess, 'run', side_effect=self.synthetic_run) as run:
            self.view = viewport.Viewport(80, 50, 2)  # fixture PNG represents 100 x 50 points
            with self.assertRaises(ValueError):
                self.view.capture_full()
            self.assertEqual(run.call_count, 1)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_display_mode_handle_released_even_on_invalid_geometry(self):
        with patch.object(viewport, '_core_graphics') as lib:
            cg = lib.return_value
            cg.CGDisplayCopyDisplayMode.return_value = 10
            cg.CGDisplayModeGetWidth.return_value = 80
            cg.CGDisplayModeGetHeight.return_value = 60
            cg.CGDisplayModeGetPixelWidth.return_value = 160
            cg.CGDisplayModeGetPixelHeight.return_value = 120
            self.assertEqual(viewport._main_geometry(), (80, 60, 2))
            cg.CGDisplayModeGetPixelHeight.return_value = 119
            with self.assertRaises(ValueError):
                viewport._main_geometry()
            self.assertEqual(cg.CGDisplayModeRelease.call_count, 2)

    def test_real_converter_crops_synthetic_pixels_only(self):
        import shutil
        import struct
        import zlib
        if not Path('/usr/bin/sips').is_file() or not shutil.which('ffmpeg'):
            self.skipTest('macOS sips and optional ffmpeg decoder required')

        def chunk(tag, body):
            return struct.pack('>I', len(body)) + tag + body + struct.pack('>I', zlib.crc32(tag + body))

        row = b'\x00' + b'\xff\x00\x00' * 48 + b'\x00\xff\x00' * 16
        image = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 64, 32, 8, 2, 0, 0, 0))
                 + chunk(b'IDAT', zlib.compress(row * 32)) + chunk(b'IEND', b''))
        view = viewport.Viewport(64, 32, 1)
        with patch.object(view, '_capture_native', side_effect=lambda dst, **kw: dst.write_bytes(image)):
            jpeg, meta = view.capture_region(48, 0, 16, 32, out_width=32)
        decoded = subprocess.run([shutil.which('ffmpeg'), '-nostdin', '-loglevel', 'error',
                                  '-protocol_whitelist', 'pipe', '-i', 'pipe:0', '-f', 'rawvideo',
                                  '-pix_fmt', 'rgb24', 'pipe:1'], input=jpeg, capture_output=True,
                                 check=True, timeout=10).stdout
        self.assertEqual(len(decoded), 16 * 32 * 3)
        self.assertGreater(min(decoded[1::3]), 245)  # every pixel green; no red neighbor
        self.assertLess(max(decoded[0::3]), 10)
        self.assertEqual(meta['region_x'], 48)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_native_capture_is_limited_to_main_display(self):
        with patch.object(viewport.subprocess, 'run', side_effect=self.synthetic_run) as run:
            self.view.capture_full()
        self.assertIn('-m', run.call_args_list[0].args[0])

    def test_running_module_does_not_capture_or_save_a_diagnostic_frame(self):
        import runpy
        with patch.object(viewport.subprocess, 'run', side_effect=AssertionError('unexpected capture')):
            runpy.run_path(viewport.__file__, run_name='__main__')


class HandoffTests(unittest.TestCase):
    def invoke(self, cmd, response):
        stdout, stderr = io.StringIO(), io.StringIO()
        args = SimpleNamespace(plain=False, prompt='fixture instruction', timeout=5)
        with patch.object(handoff, '_post', return_value=response), \
             patch.object(handoff, '_get', return_value=response), \
             patch.object(handoff, 'CONTROL', create=True) as legacy, \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cmd(args)
            legacy.write_text.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_success_output_omits_prompt_and_token_without_client_state_copy(self):
        for fn, mode in [(handoff.cmd_ask, 'awaiting_human'), (handoff.cmd_yield, 'human'),
                         (handoff.cmd_resume, 'agent'), (handoff.cmd_status, 'human')]:
            with self.subTest(fn=fn.__name__):
                response = {'ok': True, 'control': {'mode': mode, 'secure': True,
                            'prompt': 'private-fixture', 'resume_token': 'private-fixture'}}
                code, out, err = self.invoke(fn, response)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)['mode'], mode)
                self.assertNotIn('private-fixture', out + err)

    def test_commands_fail_closed_on_error_envelope_or_missing_control(self):
        for fn in (handoff.cmd_ask, handoff.cmd_status, handoff.cmd_yield,
                   handoff.cmd_resume, handoff.cmd_wait):
            for resp in ({'ok': False, 'error': 'private-fixture', 'control': {'mode': 'agent'}},
                         {'ok': True, 'control': {'mode': 'private-fixture'}}):
                with self.subTest(fn=fn.__name__), patch.object(handoff.time, 'sleep',
                        side_effect=AssertionError('error must not be polled')):
                    code, out, err = self.invoke(fn, resp)
                    self.assertNotEqual(code, 0)
                    self.assertFalse(out)
                    self.assertTrue(err)
                    self.assertNotIn('private-fixture', err)

    def test_uses_one_direct_loopback_connection_without_proxies_or_redirects(self):
        from http.client import HTTPConnection
        with patch.object(handoff, '_state', return_value={'port': 1234, 'token': 'fixture'}), \
             patch('urllib.request.urlopen', side_effect=AssertionError('proxy/redirect-capable opener')), \
             patch('http.client.HTTPConnection', autospec=HTTPConnection) as connect:
            conn = connect.return_value
            resp = conn.getresponse.return_value
            resp.status = 302
            resp.read.return_value = b'{"ok":true}'
            self.assertEqual(handoff._get('/status'), {'http_status': 302})
            connect.assert_called_once_with('127.0.0.1', 1234, timeout=20)
            self.assertEqual(conn.request.call_count, 1)
            conn.close.assert_called_once()

    def test_truncated_reply_is_not_reported_or_echoed(self):
        import http.client
        with patch.object(handoff, '_state', return_value={'port': 1234, 'token': 'fixture'}), \
             patch('http.client.HTTPConnection') as connect:
            resp = connect.return_value.getresponse.return_value
            resp.status = 200
            resp.read.side_effect = http.client.IncompleteRead(b'private-fixture')
            self.assertEqual(handoff._get('/status'), {})

    def test_http_error_body_cannot_claim_success(self):
        for method, args in [(handoff._get, ('/control',)), (handoff._post, ('/control', {}))]:
            with patch.object(handoff, '_state', return_value={'port': 1234, 'token': 'fixture'}), \
                 patch('http.client.HTTPConnection') as connect:
                resp = connect.return_value.getresponse.return_value
                resp.status = 403
                resp.read.return_value = b'{"ok":true}'
                self.assertEqual(method(*args), {'http_status': 403})
                resp.read.assert_not_called()

