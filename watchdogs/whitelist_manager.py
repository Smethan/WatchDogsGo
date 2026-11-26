"""Whitelist manager — persistent ignore list for WiFi/BLE devices.

Stores entries in a JSON file. Devices on the whitelist are silently
skipped during scans, wardriving, and attack target selection.

Because a missing whitelist silently removes that protection, the file is
written atomically (temp file, fsync, rename) with a one-generation
``.bak``, and a file that cannot be parsed is never overwritten: it is moved
aside (or restored from the backup) and the problem is exposed through
``load_error`` so the UI can tell the operator.
"""

import json
import logging
import os
import shutil
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import List

log = logging.getLogger(__name__)


@dataclass
class WhitelistEntry:
    """Single whitelist entry."""
    type: str       # "wifi" or "ble"
    mac: str        # uppercase MAC (AA:BB:CC:DD:EE:FF)
    name: str       # SSID (wifi) or device name (ble)
    added_date: str  # ISO format


class WhitelistManager:
    """Load/save/query a persistent device whitelist."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._entries: List[WhitelistEntry] = []
        self._mac_set: set[str] = set()
        # Human-readable problems for the UI; empty means "nothing to report".
        self.load_error = ""
        self.save_error = ""
        self._save_blocked = False
        self.load()

    @property
    def _backup_path(self) -> Path:
        return self._path.with_name(self._path.name + ".bak")

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    @staticmethod
    def _read_file(path: Path) -> tuple[List[WhitelistEntry], int]:
        """Parse one whitelist file.

        Returns ``(entries, skipped)``.  Raises ``OSError`` when the file
        cannot be read and ``ValueError`` (including ``JSONDecodeError`` and
        ``UnicodeDecodeError``) when its contents are not a whitelist.
        """
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            raise ValueError("expected a JSON list of entries")
        entries: List[WhitelistEntry] = []
        skipped = 0
        for item in data:
            mac = item.get("mac") if isinstance(item, dict) else None
            if not isinstance(mac, str) or not mac.strip():
                skipped += 1
                continue
            entries.append(WhitelistEntry(
                type=str(item.get("type", "ble")),
                mac=mac.strip().upper(),
                name=str(item.get("name", "")),
                added_date=str(item.get("added_date", "")),
            ))
        return entries, skipped

    def _adopt(self, entries: List[WhitelistEntry]) -> None:
        for entry in entries:
            if entry.mac not in self._mac_set:
                self._entries.append(entry)
                self._mac_set.add(entry.mac)

    def load(self) -> None:
        """Load whitelist from JSON file, never destroying an unreadable one."""
        self._entries.clear()
        self._mac_set.clear()
        self.load_error = ""
        self.save_error = ""
        self._save_blocked = False
        if not self._path.exists():
            return
        try:
            entries, skipped = self._read_file(self._path)
        except OSError as exc:
            # The file may be perfectly good (permissions, I/O hiccup), so do
            # not move or rewrite it; refuse to save until it can be read.
            self._save_blocked = True
            self.load_error = (
                f"Whitelist {self._path.name} cannot be read ({exc}); "
                "changes will not be saved")
            log.warning("Cannot read whitelist %s: %s", self._path, exc)
            return
        except ValueError as exc:
            self._recover_unparseable(exc)
            return
        self._adopt(entries)
        if skipped:
            self.load_error = (
                f"Whitelist: {skipped} malformed entr"
                f"{'y' if skipped == 1 else 'ies'} ignored")
            log.warning("Whitelist %s: %d malformed entries ignored",
                        self._path, skipped)
        log.info("Whitelist loaded: %d entries from %s",
                 len(self._entries), self._path)

    def _recover_unparseable(self, exc: Exception) -> None:
        """Keep the damaged file, then restore from ``.bak`` when possible."""
        aside = self._path.with_name(
            f"{self._path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
        log.warning("Whitelist %s is unreadable: %s", self._path, exc)
        try:
            entries, _skipped = self._read_file(self._backup_path)
        except (OSError, ValueError):
            entries = None
        try:
            if entries is None:
                # Nothing to restore: move the evidence out of the way so the
                # next save cannot overwrite it.
                os.replace(self._path, aside)
            else:
                shutil.copyfile(self._path, aside)
        except OSError as move_exc:
            self._save_blocked = True
            self.load_error = (
                f"Whitelist {self._path.name} is damaged ({exc}) and could "
                f"not be set aside ({move_exc}); changes will not be saved")
            return
        if entries is None:
            self.load_error = (
                f"Whitelist {self._path.name} was damaged ({exc}); it was "
                f"kept as {aside.name} and the whitelist is EMPTY. "
                "Re-add protected devices")
            return
        self._adopt(entries)
        if not self.save():
            self.load_error = (
                f"Whitelist {self._path.name} was damaged; {len(entries)} "
                f"entries came from the backup but could not be rewritten "
                f"({self.save_error})")
            return
        self.load_error = (
            f"Whitelist {self._path.name} was damaged; restored "
            f"{len(self._entries)} entries from the backup "
            f"(damaged copy kept as {aside.name})")

    def _write_atomic(self, data: list) -> None:
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        try:
            dir_fd = os.open(self._path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)

    def _refresh_backup(self) -> None:
        """Keep the last *valid* on-disk version as ``.bak`` (best effort)."""
        try:
            self._read_file(self._path)
        except (OSError, ValueError):
            return  # never replace a good backup with a damaged file
        try:
            tmp = self._backup_path.with_name(self._backup_path.name + ".tmp")
            shutil.copyfile(self._path, tmp)
            os.replace(tmp, self._backup_path)
        except OSError as exc:
            log.debug("Cannot refresh whitelist backup: %s", exc)

    def save(self) -> bool:
        """Save whitelist to JSON file. Returns False (and sets
        ``save_error``) when the entries could not be persisted."""
        if self._save_blocked:
            self.save_error = (
                f"{self._path.name} could not be read or set aside; "
                "not overwriting it")
            return False
        try:
            data = [asdict(e) for e in self._entries]
            if self._path.exists():
                self._refresh_backup()
            self._write_atomic(data)
        except (OSError, TypeError, ValueError) as exc:
            self.save_error = str(exc) or exc.__class__.__name__
            log.warning("Cannot save whitelist %s: %s", self._path, exc)
            return False
        self.save_error = ""
        return True

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def add(self, entry_type: str, mac: str, name: str) -> bool:
        """Add a device. Returns False if MAC already exists.

        The entry is active in memory even if it could not be persisted;
        check ``save_error`` to find out.
        """
        mac = mac.upper().strip()
        if not mac:
            return False
        if mac in self._mac_set:
            return False
        entry = WhitelistEntry(
            type=entry_type,
            mac=mac,
            name=name.strip(),
            added_date=datetime.now().strftime("%Y-%m-%d %H:%M"),
        )
        self._entries.append(entry)
        self._mac_set.add(mac)
        self.save()
        return True

    def remove(self, index: int) -> bool:
        """Remove entry by index. Returns False if out of range."""
        if index < 0 or index >= len(self._entries):
            return False
        entry = self._entries.pop(index)
        self._mac_set.discard(entry.mac)
        self.save()
        return True

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def is_blocked(self, mac: str) -> bool:
        """O(1) check if a MAC address is whitelisted."""
        return mac.upper() in self._mac_set

    @property
    def entries(self) -> List[WhitelistEntry]:
        return self._entries

    @property
    def count(self) -> int:
        return len(self._entries)
