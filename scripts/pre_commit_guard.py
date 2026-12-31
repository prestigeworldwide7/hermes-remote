#!/usr/bin/env python3
"""Refuse to commit a credential to the Hermes Remote repository.

The takeover token grants full control of this Mac. A commit that carries
one — in a source file, a log, or a state file — would publish it to anyone
who ever obtains this repository. This repository has no remote, but a
future session could add one, so the guard is permanent.

Installed as .git/hooks/pre-commit. The tracked copy lives at
scripts/pre_commit_guard.py so it is not lost if the repo is ever moved.

Usage:  scripts/pre_commit_guard.py            # check the staged content
        scripts/pre_commit_guard.py --check FILE...   # check specific files
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)

# Files that ARE credentials, by name.
CREDENTIAL_NAMES = {"token.txt", "state.json", "takeover-url.txt"}

# 32 bytes of entropy, token_urlsafe(32) -> 43 characters.
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")

# Obvious cloud / API key shapes.
KEY_RES = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"sk-[A-Za-z0-9]{24,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]

BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".mp4",
                   ".mov", ".zip", ".gz", ".ico", ".woff", ".woff2")


def looks_like_token(candidate: str) -> bool:
    """True when a 43-char run looks like a real credential.

    A separator line of dashes is 43 characters of the same alphabet but is
    obviously not a token, so require real character diversity: at least one
    digit, at least one letter, and at least 12 distinct characters.
    """
    # A snake_case identifier (a long test name) is lowercase/digits/underscores
    # only. A random 43-char token avoids all 27 uppercase and '-' symbols
    # with probability ~(37/64)**43, about 6e-11.
    if re.fullmatch(r"[a-z0-9_]+", candidate) and "_" in candidate:
        return False
    return (any(c.isdigit() for c in candidate)
            and any(c.isalpha() for c in candidate)
            and len(set(candidate)) >= 12)


# Spans that cannot be a panel token, masked before the token scan. Each is a
# self-identifying format, so a real token never matches one:
#   * runs of lowercase hex only (sha256 checksums, PNG hex dumps). A
#     token_urlsafe(32) value is drawn from 64 symbols; 43 of them all landing
#     in the 16 lowercase-hex ones is ~1e-26.
#   * npm integrity hashes, which carry an explicit "sha512-" prefix.
#   * base64 PNG data, which starts with the PNG signature "iVBORw0KGgo".
SAFE_SPANS = [
    re.compile(r"(?<![A-Za-z0-9_-])[0-9a-f]{40,}(?![A-Za-z0-9_-])"),
    re.compile(r"sha(?:256|384|512)-[A-Za-z0-9+/=]+"),
    re.compile(r"iVBORw0KGgo[A-Za-z0-9+/=]*"),
]


def mask_safe(line: str) -> str:
    for pattern in SAFE_SPANS:
        line = pattern.sub(lambda m: " " * len(m.group(0)), line)
    return line


def scan_file(path: str, problems: list) -> None:
    if not os.path.isfile(path):
        return
    if path.endswith(BINARY_SUFFIXES):
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return
    for lineno, line in enumerate(data.splitlines(), 1):
        for match in TOKEN_RE.findall(mask_safe(line)):
            if looks_like_token(match):
                problems.append(f"{path}:{lineno}: possible bearer token ({match[:6]}...)")
                return
        for pattern in KEY_RES:
            if pattern.search(line):
                problems.append(f"{path}:{lineno}: API key or private key material")
                return


def staged_files() -> list:
    out = subprocess.run(["git", "diff", "--cached", "--name-only",
                          "--diff-filter=ACM"],
                         capture_output=True, text=True, cwd=PROJECT).stdout
    return [f for f in out.split() if f]


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        files = sys.argv[2:]
    else:
        files = staged_files()

    problems: list = []
    for rel in files:
        base = os.path.basename(rel)
        if base in CREDENTIAL_NAMES or base.endswith((".log", ".log.1")):
            problems.append(f"{rel}: is a credential file")
            continue
        if rel.startswith(".audit-backup/"):
            problems.append(f"{rel}: local audit backup")
            continue
        scan_file(os.path.join(PROJECT, rel), problems)

    if problems:
        print("")
        print("COMMIT BLOCKED — credential material detected:")
        for p in problems:
            print(f"  {p}")
        print("")
        print("The takeover token grants full control of this Mac and must")
        print("never be committed. Remove it from the index (git reset <file>)")
        print("and add it to .gitignore.")
        print("")
        return 1

    print("pre-commit: no credential material in the staged content.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
