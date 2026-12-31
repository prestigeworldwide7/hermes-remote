"""The frame routes, exercised against fakes: no screen capture, no driver, no session."""
import struct
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlparse

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import server  # noqa: E402


def solid_png(w, h, value):
    raw = b''.join(b'\x00' + bytes([value]) * 3 * w for _ in range(h))
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


class BlankFrameCheck(unittest.TestCase):
    def test_small_black_frame_is_still_detected(self):
        self.assertTrue(server._is_black_png(solid_png(200, 120, 0)))
        self.assertFalse(server._is_black_png(solid_png(200, 120, 90)))

    def test_a_frame_too_large_to_be_blank_is_not_scanned(self):
        # A real desktop is hundreds of kilobytes. Unfiltering it row by row in
        # Python cost as much as the capture itself, on every frame.
        big = solid_png(8, 8, 0) + b'\0' * server._BLANK_PNG_MAX_BYTES
        with patch.object(zlib, 'decompress', side_effect=AssertionError('scanned a large frame')):
            self.assertFalse(server._is_black_png(big))


class FrameRoute(unittest.TestCase):
    def handler(self, png=b'png-one'):
        h = Mock()
        h.session.driver.desktop_frame.return_value = (png, 'capture-1', 1000, 625)
        h.session.driver.call.return_value = {'x': 321, 'y': 123.5}
        h.session.viewport.screen_w, h.session.viewport.screen_h = 1440, 900
        return h

    def get(self, h, query=''):
        with patch.object(server, 'png_to_jpeg', return_value=b'jpeg') as convert:
            server.Handler._read_route(h, '/frame.jpg', urlparse('/frame.jpg' + query))
        code, body, _ctype, headers = h._send.call_args.args
        return code, body, headers, convert

    def test_frame_carries_geometry_pointer_and_a_content_tag(self):
        code, body, headers, convert = self.get(self.handler())
        self.assertEqual((code, body), (200, b'jpeg'))
        self.assertEqual(headers['X-Capture-Id'], 'capture-1')
        self.assertEqual((headers['X-Frame-Width'], headers['X-Frame-Height']), ('1000', '625'))
        self.assertEqual((headers['X-Screen-W'], headers['X-Screen-H']), ('1440', '900'))
        self.assertEqual((headers['X-Cursor-X'], headers['X-Cursor-Y']), ('321', '123.5'))
        self.assertRegex(headers['X-Frame-Digest'], r'^[0-9a-f]{16}$')
        convert.assert_called_once()

    def test_unchanged_screen_is_answered_without_an_image(self):
        h = self.handler()
        _, _, first, _ = self.get(h)
        code, body, headers, convert = self.get(h, '?have=' + first['X-Frame-Digest'])
        self.assertEqual((code, body), (204, b''))
        convert.assert_not_called()                       # no conversion, no bytes on the wire
        self.assertEqual(headers['X-Capture-Id'], 'capture-1')  # but clicks still get a fresh capture
        self.assertEqual(h.session.latest_capture, 'capture-1')

    def test_changed_screen_or_malformed_tag_gets_the_image(self):
        h = self.handler()
        _, _, first, _ = self.get(h)
        h.session.driver.desktop_frame.return_value = (b'png-two', 'capture-2', 1000, 625)
        code, _, headers, _ = self.get(h, '?have=' + first['X-Frame-Digest'])
        self.assertEqual(code, 200)
        self.assertNotEqual(headers['X-Frame-Digest'], first['X-Frame-Digest'])
        for bad in ('', 'zz', headers['X-Frame-Digest'].upper(), headers['X-Frame-Digest'] + '0', '../etc'):
            self.assertEqual(self.get(h, '?have=' + bad)[0], 200)

    def test_pointer_and_geometry_are_best_effort(self):
        h = self.handler()
        h.session.driver.call.side_effect = RuntimeError('fixture: no pointer')
        type(h.session.viewport).screen_w = property(lambda _s: (_ for _ in ()).throw(ValueError('fixture: no display')))
        code, _, headers, _ = self.get(h)
        self.assertEqual(code, 200)
        self.assertFalse([k for k in headers if k.startswith(('X-Cursor', 'X-Screen'))])

    def test_capture_failure_is_a_503_not_a_stale_image(self):
        h = self.handler()
        h.session.driver.desktop_frame.side_effect = RuntimeError('fixture screen offline')
        with patch.object(server, 'png_to_jpeg', return_value=b'jpeg'):
            server.Handler._read_route(h, '/frame.jpg', urlparse('/frame.jpg'))
        h._send.assert_not_called()
        self.assertEqual(h._json.call_args.args[0], 503)


class ViewRoute(unittest.TestCase):
    def test_unchanged_crop_is_answered_without_an_image(self):
        h = Mock()
        view = h.session.viewport
        view.screen_w, view.screen_h = 1440, 900
        view.capture_region.return_value = (b'crop-bytes', dict(region_x=10, region_y=20, region_w=100, region_h=50,
                                                               screen_w=1440, screen_h=900, scale=2))
        h.session.driver.call.return_value = {'x': 5, 'y': 6}
        server.Handler._read_route(h, '/view.jpg', urlparse('/view.jpg?x=10&y=20&w=100&h=50&cursor=0'))
        code, body, _, headers = h._send.call_args.args
        self.assertEqual((code, body), (200, b'crop-bytes'))
        self.assertEqual(view.capture_region.call_args.kwargs['with_cursor'], False)
        self.assertEqual((headers['X-Region-X'], headers['X-Cursor-X']), ('10', '5'))
        server.Handler._read_route(h, '/view.jpg', urlparse('/view.jpg?x=10&y=20&w=100&h=50&have=' + headers['X-Frame-Digest']))
        code, body, _, again = h._send.call_args.args
        self.assertEqual((code, body), (204, b''))
        self.assertEqual(again['X-Region-W'], '100')


if __name__ == '__main__':
    unittest.main()
