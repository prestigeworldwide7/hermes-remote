"""Install only this project's locally verified app bundle, without opening it or altering TCC."""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from companion_runtime import BID, BUNDLE, valid_bundle


def signature_ok(bundle):
    # Apple codesign accepts valid ad-hoc signatures; this is integrity, not notarization.
    return subprocess.run(['/usr/bin/codesign','--verify','--deep','--strict',str(bundle)],
                          capture_output=True,timeout=60).returncode == 0


def copy_bundle(source,dest):
    subprocess.run(['/usr/bin/ditto',str(source),str(dest)], check=True,timeout=120)


def install(source,dest):
    if source.is_symlink() or not valid_bundle(source) or not signature_ok(source):
        raise ValueError('Not a verified Hermes Remote application bundle')
    if os.path.lexists(dest) and (dest.is_symlink() or not valid_bundle(dest) or not signature_ok(dest)):
        raise ValueError('Existing destination is not a verified Hermes Remote bundle; left untouched')
    dest.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.hermes-remote-install-',dir=dest.parent) as tmp:
        staged=Path(tmp)/'staged.app'; copy_bundle(source,staged)
        if not valid_bundle(staged) or not signature_ok(staged):
            raise ValueError('Copied bundle failed integrity check')
        backup=Path(tmp)/'previous.app'
        if dest.exists(): dest.rename(backup)
        try:
            staged.rename(dest)
        except OSError:
            if backup.exists(): backup.rename(dest)
            raise
    return dest


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('built_app',type=Path); args=parser.parse_args()
    try:
        print(install(args.built_app,BUNDLE))
    except (ValueError,OSError,subprocess.SubprocessError) as exc:
        print(f'Install refused: {exc}',file=sys.stderr);sys.exit(1)
