"""Offline helper transport tests. The real helper is never launched here."""
import importlib.util
from pathlib import Path
import struct
import subprocess
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parents[1]


def chunk(kind, body):
    return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))


PNG = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
       + chunk(b'IDAT', zlib.compress(bytes(4))) + chunk(b'IEND', b''))


class TransportTests(unittest.TestCase):
    def setUp(self):
        source = ROOT / 'privacy_capture.py'
        self.assertTrue(source.is_file(), 'privacy-only transport must exist')
        spec = importlib.util.spec_from_file_location('privacy_capture', source)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def test_capture_contract(self):
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, PNG)) as run:
            self.assertEqual(self.module.capture(), (PNG, 'image/png'))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], [str(ROOT / 'native/privacy/build/privacy-capture'), '--capture-v2'])
        self.assertIs(run.call_args.kwargs['stderr'], subprocess.DEVNULL)

    def test_old_mask_only_helper_cannot_supply_a_frame(self):
        def old_helper(argv, **kwargs):
            if argv[1:] == ['--capture']:
                return subprocess.CompletedProcess(argv, 0, PNG)
            return subprocess.CompletedProcess(argv, 2, b'')

        with patch.object(subprocess, 'run', side_effect=old_helper) as run:
            with self.assertRaisesRegex(RuntimeError, '^Private capture unavailable$'):
                self.module.capture()
            run.assert_called_once()

    def test_failed_helper_discards_output_without_retry(self):
        for result in (subprocess.CompletedProcess([], 1, PNG), subprocess.CompletedProcess([], 0, b'private fixture'),
                       subprocess.CompletedProcess([], 0, PNG[:-1]), subprocess.CompletedProcess([], 0, PNG + b'surplus')):
            with self.subTest(result=result.returncode), patch.object(subprocess, 'run', return_value=result) as run:
                with self.assertRaisesRegex(RuntimeError, '^Private capture unavailable$'):
                    self.module.capture()
                self.assertEqual(run.call_count, 1)

    def test_missing_or_stalled_helper_is_not_a_fallback(self):
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired([], 1)):
            with patch.object(subprocess, 'run', side_effect=failure) as run:
                with self.assertRaisesRegex(RuntimeError, '^Private capture unavailable$'):
                    self.module.capture()
                self.assertEqual(run.call_count, 1)
