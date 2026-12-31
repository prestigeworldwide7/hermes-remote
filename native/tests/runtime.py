"""Exercise IPC and a linked fake source. Never arm the real sensor."""
from __future__ import annotations
from pathlib import Path
import select
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Fixture:
    def __init__(self, *samples: str):
        self.process = subprocess.Popen([ROOT / 'build/fixture', *samples], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        assert self.process.stdin and self.process.stdout and self.process.stderr
        self.stdin, self.stdout, self.stderr = self.process.stdin, self.process.stdout, self.process.stderr

    def cleanup(self):
        self.stdin.close()
        try:
            self.process.wait(timeout=2)
            assert self.stderr.read() == b''
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            self.stdout.close()
            self.stderr.close()


class Runtime(unittest.TestCase):
    def fixture(self, *samples: str):
        p = Fixture(*samples)
        self.addCleanup(p.cleanup)
        return p

    def expect(self, p: Fixture, line: bytes | None, timeout: float = 2):
        ready, _, _ = select.select([p.stdout], [], [], timeout)
        if line is None:
            return self.assertFalse(ready, 'unexpected output or early exit')
        self.assertTrue(ready, 'timeout waiting for protocol line')
        self.assertEqual(p.stdout.readline(), line)

    def test_disarmed_production_at_eof(self):
        exe = ROOT / 'build/input-monitor'
        self.assertTrue(exe.is_file(), 'missing native/build/input-monitor')
        run = subprocess.run([exe], input=b'DISARM\n', capture_output=True, timeout=3)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, b'', b''))

    def test_fragmented_arm_disarm_and_rearm(self):
        p = self.fixture('7', '7', '8', '90', '91')
        p.stdin.write(b'DISARM\nAR'); self.expect(p, None, .12)
        p.stdin.write(b'M\n'); self.expect(p, b'READY\n'); self.expect(p, b'INPUT\n')
        self.expect(p, None, .12)
        p.stdin.write(b'ARM\n'); self.expect(p, b'READY\n'); self.expect(p, b'INPUT\n')

    def test_batched_disarm_cancels_poll_and_skips_disarmed_activity(self):
        p = self.fixture('8', '80', '81')
        p.stdin.write(b'ARM\nDISARM\n'); self.expect(p, b'READY\n')
        self.expect(p, None, .15)
        p.stdin.write(b'ARM\n'); self.expect(p, b'READY\n'); self.expect(p, b'INPUT\n')

    def test_failure_before_ready_and_midwatch(self):
        p = self.fixture('nil', '8', 'nil')
        p.stdin.write(b'ARM\n'); self.expect(p, b'UNAVAILABLE\n')
        p.stdin.write(b'ARM\n'); self.expect(p, b'READY\n'); self.expect(p, b'UNAVAILABLE\n')
        self.expect(p, None, .12)

    def test_armed_eof_exits(self):
        p = self.fixture('1')
        p.stdin.write(b'ARM\n'); self.expect(p, b'READY\n')
        p.stdin.close(); self.assertEqual(p.process.wait(timeout=2), 0)
        self.assertEqual(p.stdout.read(), b'')

    def test_malformed_or_oversize_command_exits_without_echo(self):
        for data in (b'UNKNOWN-LONG', b'bad\n'):
            with self.subTest(data=data):
                p = self.fixture('1'); p.stdin.write(data)
                self.expect(p, b'UNAVAILABLE\n'); self.assertNotEqual(p.process.wait(timeout=2), 0)
                self.assertEqual(p.stdout.read(), b'')


if __name__ == '__main__':
    unittest.main(verbosity=2)
