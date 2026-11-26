"""Locate capture artifacts under a loot session's ``handshakes`` tree.

Serial-captured handshakes (the original path) are written straight into
``<session>/handshakes/``.  Managed C5 jobs write below
``<session>/handshakes/<device>/<boot>/<job>/``.  Loot counting, ``.22000``
generation and the WPA-sec uploader all need to agree on what exists, so they
share this walk instead of each globbing one directory level.
"""

import os
from pathlib import Path
from typing import Iterator

HANDSHAKE_DIR = "handshakes"


def iter_handshake_files(hs_dir: Path) -> Iterator[Path]:
    """Yield every regular file at any depth below ``hs_dir``.

    Symlinks are not followed and unreadable directories are skipped, so a
    capture tree that changes while it is being walked cannot raise.
    """
    for root, dirs, files in os.walk(hs_dir, onerror=lambda _exc: None):
        dirs.sort()
        base = Path(root)
        for name in sorted(files):
            path = base / name
            if not path.is_symlink():
                yield path


def handshake_dirs(loot_dir: Path) -> Iterator[Path]:
    """Yield every ``handshakes`` directory below ``loot_dir``."""
    for root, dirs, _files in os.walk(loot_dir, onerror=lambda _exc: None):
        dirs.sort()
        if HANDSHAKE_DIR in dirs:
            dirs.remove(HANDSHAKE_DIR)  # its subtree belongs to the caller
            hs_dir = Path(root) / HANDSHAKE_DIR
            if not hs_dir.is_symlink():
                yield hs_dir


def is_passive_evidence(path: Path) -> bool:
    """True for managed passive sniff output (``passive_<ns>.pcapng``).

    ``PassiveCapture`` documents that its frame counts are not claims of a
    complete or crackable handshake, so these files are uploadable evidence
    but must not inflate handshake counters.
    """
    return path.name.startswith("passive_")


def is_nested_capture(path: Path) -> bool:
    """True for a file written below ``handshakes/<device>/<boot>/<job>/``."""
    return path.parent.name != HANDSHAKE_DIR and HANDSHAKE_DIR in path.parts
