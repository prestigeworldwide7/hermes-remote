"""Privacy-only capture. Never fall back to a driver, display capture, or old frame."""
from pathlib import Path
import subprocess

_HELPER = Path(__file__).resolve().parent / 'native/privacy/build/privacy-capture'


def capture() -> tuple[bytes, str]:
    """Return a sanitized PNG in primary display points, or no image at all."""
    try:
        # Old helpers mask rather than deny unfocused secure fields. Never negotiate down.
        result = subprocess.run([str(_HELPER), '--capture-v2'], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=False, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError('Private capture unavailable') from None
    data = result.stdout
    if (result.returncode or not 45 <= len(data) <= 64 * 1024 * 1024
            or not data.startswith(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR')
            or not data.endswith(b'\x00\x00\x00\x00IEND\xaeB`\x82')):
        raise RuntimeError('Private capture unavailable')
    return data, 'image/png'
