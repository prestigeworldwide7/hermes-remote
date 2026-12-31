#!/usr/bin/env python3
"""
Native-resolution viewport capture with cursor for the Hermes Remote panel.

Why not cua-driver's `zoom` tool: it is window-scoped only (it requires a
`window_id`), so it cannot crop the desktop. Why not the agent cursor:
`set_agent_cursor_enabled` does not render into desktop captures.

What does work, and is already TCC-approved for the driver identity:

    screencapture -x -C -m -t png   native capture WITH the mouse pointer drawn
    sips -c H W --cropOffset Y X  crop to the requested region
    sips -s format jpeg -Z N      downscale and encode for the wire

So zoom is a genuine native-resolution crop: magnifying a 200x200 point
region of the screen returns sharp pixels, not an upscaled thumbnail. And
because the capture includes the pointer, the cursor is visible at the right
spot even when zoomed in.

Coordinate spaces
-----------------
screen points : e.g. 1440 x 900 logical (what the user sees and clicks)
native pixels : e.g. 2880 x 1800 backing store (scale_factor 2)

Everything on the wire is expressed in screen points. The browser asks for a
region in screen points; this module converts.
"""

from __future__ import annotations

import ctypes
import math
import struct
import subprocess
import tempfile
import threading
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _core_graphics():
    cg = ctypes.CDLL('/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics')
    display, mode = ctypes.c_uint32, ctypes.c_void_p
    for name, argtypes, restype in (
        ('CGMainDisplayID', [], display), ('CGDisplayCopyDisplayMode', [display], mode),
        ('CGDisplayModeGetWidth', [mode], ctypes.c_size_t),
        ('CGDisplayModeGetHeight', [mode], ctypes.c_size_t),
        ('CGDisplayModeGetPixelWidth', [mode], ctypes.c_size_t),
        ('CGDisplayModeGetPixelHeight', [mode], ctypes.c_size_t),
        ('CGDisplayModeRelease', [mode], None),
    ):
        fn = getattr(cg, name)
        fn.argtypes, fn.restype = argtypes, restype
    return cg


def _main_geometry():
    # Display-mode metadata only; no pixels, window list, or Accessibility calls.
    cg = _core_graphics()
    mode = cg.CGDisplayCopyDisplayMode(cg.CGMainDisplayID())
    if not mode:
        raise ValueError('main display unavailable')
    try:
        w, h = cg.CGDisplayModeGetWidth(mode), cg.CGDisplayModeGetHeight(mode)
        pw, ph = cg.CGDisplayModeGetPixelWidth(mode), cg.CGDisplayModeGetPixelHeight(mode)
        if min(w, h, pw, ph) <= 0 or pw * h != ph * w:
            raise ValueError('unsupported main display geometry')
        return w, h, pw / w
    finally:
        cg.CGDisplayModeRelease(mode)


class Viewport:
    """Captures a screen region at native resolution, pointer included."""

    def __init__(self, screen_w=None, screen_h=None, scale=None):
        self._fixed_geometry = None
        if any(v is not None for v in (screen_w, screen_h, scale)):
            if not all(isinstance(v, (float, int)) and math.isfinite(v) and v > 0
                       for v in (screen_w, screen_h, scale)):
                raise ValueError('specify a complete positive viewport geometry')
            self._fixed_geometry = screen_w, screen_h, scale
        # screencapture cannot run twice at once reliably; serialize captures
        # so a second request waits instead of failing.
        self._lock = threading.Lock()

    def _geometry(self):
        return self._fixed_geometry or _main_geometry()

    @property
    def screen_w(self):
        return self._geometry()[0]

    @property
    def screen_h(self):
        return self._geometry()[1]

    @property
    def scale(self):
        return self._geometry()[2]

    def _capture_native(self, dst: Path, with_cursor: bool = True) -> None:
        cmd = ["screencapture", "-x", "-m", "-t", "png"]
        if with_cursor:
            cmd.insert(2, "-C")
        cmd.append(str(dst))
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=20, check=True)

    def capture_region(self, x: float, y: float, w: float, h: float,
                       out_width: int = 1000, quality: int = 72,
                       with_cursor: bool = True) -> tuple[bytes, dict]:
        """Capture a screen-point region as JPEG.

        Returns (jpeg_bytes, meta). meta describes the actual crop in screen points
        and the display geometry used for it.
        """
        with self._lock:
            return self._capture_region_locked(x, y, w, h, out_width, quality,
                                               with_cursor)

    def _capture_region_locked(self, x, y, w, h, out_width, quality,
                               with_cursor) -> tuple[bytes, dict]:
        if type(out_width) is not int or not 1 <= out_width <= 4000:
            raise ValueError('invalid output size')
        if type(quality) is not int or not 0 <= quality <= 100:
            raise ValueError('invalid JPEG quality')
        x, y, w, h = map(float, (x, y, w, h))
        if not all(map(math.isfinite, (x, y, w, h))) or w <= 0 or h <= 0:
            raise ValueError("invalid capture region")

        screen_w, screen_h, scale = self._geometry()

        def span(start, length, limit):
            left, right = max(0, start), min(limit, start + length)
            if left >= right:
                raise ValueError("empty capture region")
            # Round inwards; never expose pixels outside the requested box.
            a, b = math.ceil(left * scale), math.floor(right * scale)
            if a >= b:
                raise ValueError("subpixel capture region")
            return a, b - a

        nx, nw = span(x, w, screen_w)
        ny, nh = span(y, h, screen_h)

        # The directory is created mode 0700 before any image is written.
        # Include the capture itself in cleanup: timeout can leave a partial PNG.
        with tempfile.TemporaryDirectory(prefix="hermes-remote-view-") as tmp:
            src, cropped, jpeg = (Path(tmp) / n for n in ("native.png", "crop.png", "view.jpg"))
            self._capture_native(src, with_cursor=with_cursor)
            # Refuse stale geometry instead of cropping different on-screen content.
            with src.open("rb") as image:
                header = image.read(24)
            if (len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                    or struct.unpack(">II", header[16:]) != (screen_w * scale,
                                                              screen_h * scale)):
                raise ValueError("unexpected main display capture dimensions")

            # sips mis-crops some zero-left offsets (including centering 0,0).
            # Pad symmetrically so both offsets are unambiguously positive.
            ox, oy = nx, ny
            if nx == 0 and (nw, nh) != (screen_w * scale, screen_h * scale):
                padded = Path(tmp) / 'border.png'
                subprocess.run(['sips', '-p', str(int(screen_h * scale) + 2),
                                str(int(screen_w * scale) + 2), str(src), '--out', str(padded)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=True)
                src, ox, oy = padded, nx + 1, ny + 1
            subprocess.run(
                ["sips", "-c", str(nh), str(nw), "--cropOffset", str(oy), str(ox),
                 str(src), "--out", str(cropped)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=20, check=True)

            subprocess.run(
                ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality),
                 "-Z", str(int(out_width)), str(cropped), "--out", str(jpeg)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=20, check=True)

            data = jpeg.read_bytes()
            meta = {
                "region_x": nx / scale, "region_y": ny / scale,
                "region_w": nw / scale, "region_h": nh / scale,
                "screen_w": screen_w, "screen_h": screen_h,
                "scale": scale,
                "cursor": with_cursor,
            }
            return data, meta

    def capture_full(self, out_width: int = 1000, quality: int = 72,
                     with_cursor: bool = True) -> tuple[bytes, dict]:
        return self.capture_region(0, 0, self.screen_w, self.screen_h,
                                   out_width=out_width, quality=quality,
                                   with_cursor=with_cursor)
