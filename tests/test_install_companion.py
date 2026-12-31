"""Installer logic only, with a synthetic bundle and no real GUI or server."""
import os
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

class Install(unittest.TestCase):
    def test_copy_is_verified_and_unknown_existing_app_is_not_replaced(self):
        self.assertTrue((ROOT/'install_companion.py').is_file(), 'safe companion installer missing')
        import install_companion as i
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); source=root/'build/Hermes Remote.app'; bin=source/'Contents/MacOS'; bin.mkdir(parents=True)
            plist=source/'Contents/Info.plist'; plist.write_bytes(plistlib.dumps({'CFBundleIdentifier':i.BID,'CFBundleExecutable':'example'})); (bin/'example').write_bytes(b'fixture'); (bin/'example').chmod(0o700)
            dest=root/'Applications/Hermes Remote.app'
            with patch.object(i,'signature_ok',return_value=True), patch.object(i,'copy_bundle',side_effect=lambda a,b:i.shutil.copytree(a,b,symlinks=True)):
                i.install(source,dest);self.assertTrue(i.valid_bundle(dest))
                (dest/'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier':'other'}))
                with self.assertRaises(ValueError): i.install(source,dest)
                self.assertTrue(dest.exists());self.assertFalse(i.valid_bundle(dest))

    def test_unsigned_source_never_replaces_user_bundle(self):
        self.assertTrue((ROOT/'install_companion.py').is_file())
        import install_companion as i
        with tempfile.TemporaryDirectory() as d,patch.object(i,'valid_bundle',return_value=True),patch.object(i,'signature_ok',return_value=False):
            a,b=Path(d)/'src',Path(d)/'dst';a.mkdir();b.mkdir();(b/'keep').touch()
            with self.assertRaises(ValueError):i.install(a,b)
            self.assertTrue((b/'keep').is_file())

if __name__=='__main__':unittest.main()
