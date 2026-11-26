"""Loot manager — persists all captured data to disk.

Session directory layout:
    <app_dir>/loot/<YYYY-MM-DD_HH-MM-SS>/
        serial_full.log          – every line from ESP32 (timestamped)
        scan_results.csv         – networks found during scan
        sniffer_aps.csv          – access points from sniffer
        sniffer_probes.csv       – probe requests captured
        handshakes/
            <ssid>_<bssid>.txt   – handshake metadata from serial
            <ssid>_<bssid>.pcapng – radiotap capture (from start_handshake_serial)
            <ssid>_<bssid>.hccapx – hashcat format (from start_handshake_serial)
            <ssid>_<bssid>.22000 – hc22000 hash (auto-generated from complete hccapx)
        portal_passwords.log     – portal form submissions
        evil_twin_capture.log    – evil twin captured data
        attacks.log              – attack start/stop events
"""

import base64
import binascii
import csv
import io
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from .app_state import AppState, Network, SnifferAP, ProbeEntry
from .handshake_files import iter_handshake_files, is_passive_evidence
from .pcapng import rebase_boot_timestamps, validate_pcapng

log = logging.getLogger(__name__)

_PCAP_META_RE = re.compile(
    r"^SSID:[ \t]*(?P<ssid>.*?)[ \t]+AP:[ \t]*"
    r"(?P<bssid>(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})$"
)
_CAPTURE_KINDS = {"VALID", "PMKID", "PARTIAL"}
_HCCAPX_SIZE = 393
# Must match projectZero: beacon + association + M1-M4, each bounded to 512 bytes.
_TARGET_PCAP_MAX = 24 + 6 * (16 + 512)
_TARGET_PCAPNG_MAX = 4096
_CAPTURE_FORMAT_PCAPNG = "PCAPNG"


def _fsync_file(fh) -> None:
    """Flush Python buffer + OS page cache to physical disk.

    Without this, `with open(...).write(...)` only pushes bytes down to the
    OS cache. If the uConsole battery dies before Linux lazily writes that
    cache back to the eMMC/SD, the data is gone. fsync makes the write
    survive a hard power cut. Costs ~5–20 ms on SD — cheap per event,
    expensive per frame, so call it only from discrete save-on-event paths.
    """
    try:
        fh.flush()
        os.fsync(fh.fileno())
    except OSError:
        pass


def _sync_append(path: Path, text: str, encoding: str = "utf-8",
                 newline: Optional[str] = None) -> None:
    """Append text to path and fsync. Silently ignores I/O errors."""
    try:
        kwargs = {"encoding": encoding}
        if newline is not None:
            kwargs["newline"] = newline
        with open(path, "a", **kwargs) as fh:
            fh.write(text)
            _fsync_file(fh)
    except OSError:
        pass


def _sync_write(path: Path, text: str, encoding: str = "utf-8",
                newline: Optional[str] = None) -> None:
    """Write text to path and fsync. Silently ignores I/O errors."""
    try:
        kwargs = {"encoding": encoding}
        if newline is not None:
            kwargs["newline"] = newline
        with open(path, "w", **kwargs) as fh:
            fh.write(text)
            _fsync_file(fh)
    except OSError:
        pass


class LootManager:
    """Manages a per-session loot directory and auto-saves captured data."""

    @property
    def session_dir(self) -> str:
        return str(self._session)

    def __init__(self, app_dir: str, gps_manager=None) -> None:
        self._gps = gps_manager  # Optional GpsManager for geo-tagging
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self._base = Path(app_dir) / "loot"
        self._session = self._base / ts
        self._serial_fh: Optional[io.TextIOWrapper] = None
        self._serial_last_flush = time.monotonic()
        self._handshake_dir: Optional[Path] = None
        self._session_active = False

        # Handshake metadata parser state (from serial log keywords)
        self._hs_buffer: List[str] = []
        self._hs_collecting = False

        # PCAP base64 parser state (from start_handshake_serial command)
        # Firmware outputs:
        #   --- PCAP BEGIN ---
        #   <base64 lines>
        #   --- PCAP END ---
        #   PCAP_SIZE: <N>
        #   --- PCAPNG BEGIN --- / END / PCAPNG_SIZE: <N> (firmware 1.7.12+)
        #   --- HCCAPX BEGIN ---
        #   <base64 lines>
        #   --- HCCAPX END ---
        #   SSID: <ssid>  AP: <bssid>
        self._pcap_collecting = False
        self._pcap_b64_lines: List[str] = []
        self._pcapng_collecting = False
        self._pcapng_b64_lines: List[str] = []
        self._hccapx_collecting = False
        self._hccapx_b64_lines: List[str] = []
        self._pcap_meta_ssid = "unknown"
        self._pcap_meta_bssid = "unknown"
        self._pcap_capture_kind: Optional[str] = None
        self._pcap_expected_size: Optional[int] = None
        self._pcapng_expected_size: Optional[int] = None
        self._pcapng_required = False
        self._pcap_protocol_error = False

        # Aggregate loot database
        self._db_path = self._base / "loot_db.json"
        self._db: dict = {}
        self._session_key = ts

        try:
            self._session.mkdir(parents=True, exist_ok=True)
            (self._session / "handshakes").mkdir(exist_ok=True)
            self._handshake_dir = self._session / "handshakes"
            self._serial_fh = open(
                self._session / "serial_full.log", "a", encoding="utf-8"
            )
            self._session_active = True
            log.info("Loot session: %s", self._session)
        except OSError as exc:
            log.error("Cannot create loot directory: %s", exc)

        # Load or build aggregate loot database
        self._db = self._load_or_build_db()

        # Wi-Fi/BLE scans arrive in bursts. Re-reading and atomically rewriting
        # the complete CSV for every observation used to block the Pyxel thread
        # for the duration of each burst. Keep the de-duplication indexes in
        # memory and let one worker coalesce durable snapshots.
        self._init_scan_loot_state(async_writes=True)
        self._scan_loot_thread = threading.Thread(
            target=self._scan_loot_writer_loop,
            name="loot-scan-writer",
            daemon=True,
        )
        self._scan_loot_thread.start()

        # Periodic background sync — protects against power loss between
        # event-driven fsyncs. Every BACKUP_INTERVAL seconds it fsyncs the
        # open serial log handle and calls os.sync() so everything still
        # sitting in the OS page cache gets pushed to the SD card.
        self._backup_stop = False
        self._backup_thread = threading.Thread(
            target=self._periodic_backup_loop,
            name="loot-backup",
            daemon=True,
        )
        self._backup_thread.start()

    BACKUP_INTERVAL = 30  # seconds between sync passes
    SCAN_LOOT_WRITE_DELAY = 0.20  # quiet period that closes one result burst
    SCAN_LOOT_WRITE_MAX_DELAY = 1.0  # bound hard-crash exposure under load

    def _init_scan_loot_state(self, *, async_writes: bool) -> None:
        """Create the session-resident scan indexes and writer controls."""
        self._scan_loot_lock = threading.Lock()
        self._scan_loot_write_lock = threading.Lock()
        self._scan_loot_event = threading.Event()
        self._scan_loot_stop = False
        self._scan_loot_async = async_writes
        self._wardrive_rows = None
        self._wardrive_index = {}
        self._wardrive_revision = 0
        self._wardrive_written_revision = 0
        self._bt_rows = None
        self._bt_index = set()
        self._bt_revision = 0
        self._bt_written_revision = 0
        self._cell_diagnostic_lines = []

    def _ensure_scan_loot_state(self) -> None:
        """Initialize synchronous state for small test/embedded instances.

        A few callers construct LootManager with ``__new__``. Keeping that
        supported also makes the individual save methods useful in isolation.
        Normal application instances initialize the asynchronous worker in
        ``__init__``.
        """
        if not hasattr(self, "_scan_loot_lock"):
            self._init_scan_loot_state(async_writes=False)

    def _load_wardrive_rows_locked(self) -> None:
        if self._wardrive_rows is not None:
            return
        rows = []
        path = self._session / "wardriving.csv"
        if path.is_file():
            try:
                with path.open(newline="", encoding="utf-8") as stream:
                    next(stream, None)  # WiGLE pre-header
                    rows = [dict(row) for row in csv.DictReader(stream)]
            except OSError as exc:
                log.error("Cannot load wardriving observations: %s", exc)
        self._wardrive_rows = rows
        self._wardrive_index = {
            (row.get("Type", ""), row.get("MAC", "").upper()): index
            for index, row in enumerate(rows)
            if row.get("Type") in ("WIFI", "BLE") and row.get("MAC")
        }

    def _load_bt_rows_locked(self) -> None:
        if self._bt_rows is not None:
            return
        rows = []
        path = self._session / "bt_devices.csv"
        if path.is_file():
            try:
                with path.open(newline="", encoding="utf-8") as stream:
                    rows = [dict(row) for row in csv.DictReader(stream)]
            except OSError as exc:
                log.error("Cannot load Bluetooth observations: %s", exc)
        self._bt_rows = rows
        self._bt_index = {
            row.get("mac", "").upper() for row in rows if row.get("mac")
        }

    def _queue_scan_loot_write(self) -> None:
        if self._scan_loot_async:
            self._scan_loot_event.set()
        else:
            # Preserve immediate persistence for standalone/test instances.
            self._write_scan_loot_snapshots()

    def checkpoint_scan_loot(self) -> None:
        """Request a durable checkpoint without blocking the display loop."""
        self._ensure_scan_loot_state()
        self._queue_scan_loot_write()

    def _write_scan_loot_snapshots(self) -> None:
        """Atomically persist the newest WiGLE/BLE snapshots.

        Only this routine performs the relatively expensive full-file writes.
        Observations may continue updating the in-memory indexes while a
        snapshot is being serialized; a newer revision then schedules another
        pass rather than blocking the producer.
        """
        self._ensure_scan_loot_state()
        retry = False
        with self._scan_loot_write_lock:
            with self._scan_loot_lock:
                wardrive_revision = self._wardrive_revision
                wardrive_rows = (None if self._wardrive_rows is None
                                  or wardrive_revision == self._wardrive_written_revision
                                  else list(self._wardrive_rows))
                bt_revision = self._bt_revision
                bt_rows = (None if self._bt_rows is None
                           or bt_revision == self._bt_written_revision
                           else list(self._bt_rows))
                cell_lines = list(self._cell_diagnostic_lines)

            wardrive_ok = wardrive_rows is None
            if wardrive_rows is not None:
                path = self._session / "wardriving.csv"
                try:
                    temp = path.with_suffix(".csv.tmp")
                    with temp.open("w", newline="", encoding="utf-8") as stream:
                        stream.write(self._WIGLE_PRE_HEADER)
                        writer = csv.DictWriter(
                            stream, fieldnames=self._WIGLE_FIELDS,
                            extrasaction="ignore", lineterminator="\n")
                        writer.writeheader()
                        writer.writerows(wardrive_rows)
                        _fsync_file(stream)
                    temp.replace(path)
                    wardrive_ok = True
                except OSError as exc:
                    log.error("Cannot save wardriving observations: %s", exc)

            bt_ok = bt_rows is None
            if bt_rows is not None:
                path = self._session / "bt_devices.csv"
                fields = ("timestamp", "mac", "rssi", "name", "airtag",
                          "smarttag", "lat", "lon")
                try:
                    temp = path.with_suffix(".csv.tmp")
                    with temp.open("w", newline="", encoding="utf-8") as stream:
                        writer = csv.DictWriter(
                            stream, fieldnames=fields, extrasaction="ignore",
                            lineterminator="\n")
                        writer.writeheader()
                        writer.writerows(bt_rows)
                        _fsync_file(stream)
                    temp.replace(path)
                    bt_ok = True
                except OSError as exc:
                    log.error("Cannot save Bluetooth observations: %s", exc)

            cell_ok = not cell_lines
            if cell_lines:
                try:
                    path = self._session / "cell_diagnostics.jsonl"
                    with path.open("a", encoding="utf-8") as stream:
                        stream.writelines(cell_lines)
                        _fsync_file(stream)
                    cell_ok = True
                except OSError as exc:
                    log.error("Cannot save cell diagnostics: %s", exc)

            with self._scan_loot_lock:
                if wardrive_ok:
                    self._wardrive_written_revision = max(
                        self._wardrive_written_revision, wardrive_revision)
                if bt_ok:
                    self._bt_written_revision = max(
                        self._bt_written_revision, bt_revision)
                if cell_ok:
                    del self._cell_diagnostic_lines[:len(cell_lines)]
                retry = (self._wardrive_revision != self._wardrive_written_revision
                         or self._bt_revision != self._bt_written_revision
                         or bool(self._cell_diagnostic_lines))
        if retry and self._scan_loot_async and not self._scan_loot_stop:
            self._scan_loot_event.set()

    def _scan_loot_writer_loop(self) -> None:
        """Coalesce result bursts and checkpoint them away from Pyxel."""
        while True:
            self._scan_loot_event.wait()
            self._scan_loot_event.clear()
            if self._scan_loot_stop:
                self._write_scan_loot_snapshots()
                return
            # Wait for a short quiet period so one firmware batch becomes one
            # disk write. Continuous host BLE traffic cannot postpone a write
            # past MAX_DELAY, keeping hard-crash exposure bounded.
            started = time.monotonic()
            quiet_deadline = started + self.SCAN_LOOT_WRITE_DELAY
            hard_deadline = started + self.SCAN_LOOT_WRITE_MAX_DELAY
            while not self._scan_loot_stop:
                now = time.monotonic()
                remaining = min(quiet_deadline, hard_deadline) - now
                if remaining <= 0:
                    break
                if self._scan_loot_event.wait(remaining):
                    self._scan_loot_event.clear()
                    quiet_deadline = time.monotonic() + self.SCAN_LOOT_WRITE_DELAY
            self._write_scan_loot_snapshots()
            if self._scan_loot_stop:
                return

    def _periodic_backup_loop(self) -> None:
        """Run on a daemon thread; fsync the serial log and os.sync the FS.

        os.sync() is a syscall that schedules all dirty pages across every
        mounted filesystem to be written out. It can take ~100 ms–2 s on a
        busy SD card, which is why it runs off the game loop thread.
        """
        while not self._backup_stop:
            # Use short sleeps so shutdown is responsive
            for _ in range(self.BACKUP_INTERVAL):
                if self._backup_stop:
                    return
                time.sleep(1)
            self.flush_all()

    def flush_all(self) -> None:
        """Force every buffered write to reach the SD card.

        Safe to call from any thread. Called automatically every
        BACKUP_INTERVAL seconds; also hookable for pre-shutdown flushes.
        """
        if hasattr(self, "_scan_loot_lock"):
            self._write_scan_loot_snapshots()
        fh = self._serial_fh
        if fh is not None:
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except (OSError, ValueError):
                pass  # Handle may be closed mid-call; ignore.
        try:
            os.sync()
        except AttributeError:
            pass  # Non-POSIX — nothing else we can do.

    @property
    def session_path(self) -> str:
        return str(self._session)

    @property
    def active(self) -> bool:
        return self._session_active

    @property
    def loot_root(self) -> Path:
        """Root loot directory (contains all session dirs)."""
        return self._base

    # ------------------------------------------------------------------
    # Aggregate loot database
    # ------------------------------------------------------------------

    def _load_or_build_db(self) -> dict:
        """Load loot_db.json, or rebuild from session dirs if missing/corrupt."""
        if self._db_path.is_file():
            try:
                with open(self._db_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if (isinstance(data, dict) and data.get("version", 0) >= 2
                        and "sessions" in data):
                    log.info("Loot DB loaded: %d sessions", len(data.get("sessions", {})))
                    return data
            except (json.JSONDecodeError, OSError) as exc:
                log.warning("Loot DB corrupted (%s), rebuilding", exc)
        return self._rebuild_db()

    def _rebuild_db(self) -> dict:
        """Scan all loot session directories and build the DB from scratch.

        Also generates .22000 files retroactively for any .hccapx that
        doesn't already have a corresponding .22000 file.
        """
        db: dict = {"version": 2, "sessions": {}, "totals": {}}
        if not self._base.is_dir():
            return db
        for entry in sorted(self._base.iterdir()):
            if not entry.is_dir():
                continue
            name = entry.name
            if len(name) >= 19 and name[4] == "-" and name[7] == "-" and name[10] == "_":
                self._retroactive_22000(entry)
                db["sessions"][name] = self._scan_session_dir(entry)
        self._recalc_totals(db)
        self._save_db(db)
        log.info("Loot DB rebuilt: %d sessions", len(db["sessions"]))
        return db

    def _retroactive_22000(self, session_path: Path) -> None:
        """Generate .22000 for any .hccapx without a matching .22000."""
        hs_dir = session_path / "handshakes"
        if not hs_dir.is_dir():
            return
        try:
            # Recursive: managed C5 jobs write below handshakes/<dev>/<boot>/<job>/.
            for f in iter_handshake_files(hs_dir):
                if f.suffix == ".hccapx" and not f.with_suffix(".22000").exists():
                    self._try_generate_22000(f)
        except OSError:
            pass

    def _scan_session_dir(self, session_path: Path) -> dict:
        """Count loot items in a single session directory."""
        counts = {"pcap": 0, "hccapx": 0, "hc22000": 0, "passwords": 0, "et_captures": 0,
                  "mc_nodes": 0, "mc_messages": 0,
                  "mt_nodes": 0, "mt_messages": 0,
                  "rns_contacts": 0, "rns_messages": 0,
                  "bt_devices": 0, "bt_airtags": 0,
                  "bt_smarttags": 0, "bt_devices_gps": 0, "wardriving": 0, "adsb": 0,
                  "wardriving_wifi": 0, "wardriving_ble": 0,
                  "cell_observations": 0, "cell_cells": 0, "mitm_pcaps": 0}
        hs_dir = session_path / "handshakes"
        if hs_dir.is_dir():
            try:
                # Managed C5 jobs write below handshakes/<dev>/<boot>/<job>/,
                # so walk recursively.  Passive sniff output is evidence, not
                # a handshake claim, and is left out of the pcap count.
                for f in iter_handshake_files(hs_dir):
                    if f.suffix in (".pcap", ".pcapng"):
                        if not is_passive_evidence(f):
                            counts["pcap"] += 1
                    elif f.suffix == ".hccapx":
                        counts["hccapx"] += 1
                    elif f.suffix == ".22000":
                        counts["hc22000"] += 1
            except OSError:
                pass
        pw_file = session_path / "portal_passwords.log"
        if pw_file.is_file():
            try:
                # Only count lines that contain captured POST form data —
                # the log file also stores diagnostic events (client connects,
                # channel switches) which shouldn't inflate the password
                # count on the loot screen.
                with open(pw_file, encoding="utf-8") as f:
                    counts["passwords"] = sum(
                        1 for line in f
                        if "received post" in line.lower()
                        or "form submission" in line.lower())
            except OSError:
                pass
        et_file = session_path / "evil_twin_capture.log"
        if et_file.is_file():
            try:
                # Same filter as portal_passwords.log above — keep raw events
                # in the file for forensics but only count actual captures.
                with open(et_file, encoding="utf-8") as f:
                    counts["et_captures"] = sum(
                        1 for line in f
                        if "received post" in line.lower()
                        or "form submission" in line.lower())
            except OSError:
                pass
        mc_nodes_file = session_path / "meshcore_nodes.csv"
        if mc_nodes_file.is_file():
            try:
                lines = sum(1 for _ in open(mc_nodes_file, encoding="utf-8"))
                counts["mc_nodes"] = max(0, lines - 1)  # minus header
            except OSError:
                pass
        mc_msgs_file = session_path / "meshcore_messages.log"
        if mc_msgs_file.is_file():
            try:
                counts["mc_messages"] = sum(1 for _ in open(mc_msgs_file, encoding="utf-8"))
            except OSError:
                pass
        mt_nodes_file = session_path / "meshtastic_nodes.csv"
        if mt_nodes_file.is_file():
            try:
                lines = sum(1 for _ in open(mt_nodes_file, encoding="utf-8"))
                counts["mt_nodes"] = max(0, lines - 1)
            except OSError:
                pass
        mt_msgs_file = session_path / "meshtastic_messages.log"
        if mt_msgs_file.is_file():
            try:
                counts["mt_messages"] = sum(
                    1 for _ in open(mt_msgs_file, encoding="utf-8"))
            except OSError:
                pass
        rns_contacts_file = session_path / "reticulum_contacts.csv"
        if rns_contacts_file.is_file():
            try:
                counts["rns_contacts"] = max(
                    0, sum(1 for _ in open(
                        rns_contacts_file, encoding="utf-8")) - 1)
            except OSError:
                pass
        rns_messages_file = session_path / "reticulum_messages.log"
        if rns_messages_file.is_file():
            try:
                counts["rns_messages"] = sum(
                    1 for _ in open(rns_messages_file, encoding="utf-8"))
            except OSError:
                pass
        bt_dev_file = session_path / "bt_devices.csv"
        if bt_dev_file.is_file():
            try:
                gps_count = 0
                total = 0
                for i, parts in enumerate(csv.reader(open(bt_dev_file, newline="", encoding="utf-8"))):
                    if i == 0:
                        continue  # skip header
                    total += 1
                    # lat,lon are last two columns
                    if len(parts) >= 8:
                        try:
                            lat = float(parts[-2])
                            lon = float(parts[-1])
                            if lat != 0.0 or lon != 0.0:
                                gps_count += 1
                        except ValueError:
                            pass
                counts["bt_devices"] = total
                counts["bt_devices_gps"] = gps_count
            except OSError:
                pass
        bt_at_file = session_path / "bt_airtag.log"
        if bt_at_file.is_file():
            try:
                total_at = 0
                total_st = 0
                for line in open(bt_at_file, encoding="utf-8"):
                    if "AirTags:" in line:
                        try:
                            part = line.split("AirTags:")[1].split("|")[0].strip()
                            total_at = max(total_at, int(part))
                        except (ValueError, IndexError):
                            pass
                    if "SmartTags:" in line:
                        try:
                            part = line.split("SmartTags:")[1].strip()
                            total_st = max(total_st, int(part))
                        except (ValueError, IndexError):
                            pass
                counts["bt_airtags"] = total_at
                counts["bt_smarttags"] = total_st
            except OSError:
                pass
        wd_file = session_path / "wardriving.csv"
        if wd_file.is_file():
            try:
                with open(wd_file, newline="", encoding="utf-8") as f:
                    next(f, None)
                    rows = list(csv.DictReader(f))
                cell_types = {"GSM", "WCDMA", "LTE", "NR"}
                cells = [row for row in rows if row.get("Type", "").upper() in cell_types]
                counts["wardriving"] = len(rows)
                counts["wardriving_wifi"] = sum(1 for row in rows if row.get("Type", "WIFI").upper() == "WIFI")
                counts["wardriving_ble"] = sum(1 for row in rows if row.get("Type", "").upper() in ("BT", "BLE"))
                counts["cell_observations"] = len(cells)
                counts["cell_cells"] = len({row.get("MAC", "") for row in cells if row.get("MAC")})
            except OSError:
                pass
        adsb_file = session_path / "adsb_aircraft.csv"
        if adsb_file.is_file():
            try:
                counts["adsb"] = max(0, sum(1 for _ in open(adsb_file, encoding="utf-8")) - 1)  # minus header
            except OSError:
                pass
        mitm_dir = session_path / "mitm"
        if mitm_dir.is_dir():
            try:
                counts["mitm_pcaps"] = sum(
                    1 for f in mitm_dir.iterdir()
                    if f.suffix in (".pcap", ".pcapng")
                )
            except OSError:
                pass
        return counts

    def _recalc_totals(self, db: dict) -> None:
        """Recalculate totals from all session entries."""
        keys = ("pcap", "hccapx", "hc22000", "passwords", "et_captures",
                "mc_nodes", "mc_messages", "mt_nodes", "mt_messages",
                "rns_contacts", "rns_messages",
                "bt_devices", "bt_airtags", "bt_smarttags",
                "bt_devices_gps", "wardriving", "wardriving_wifi", "wardriving_ble",
                "cell_observations", "cell_cells", "adsb")
        totals: dict = {k: 0 for k in keys}
        totals["sessions"] = len(db["sessions"])
        for session_counts in db["sessions"].values():
            for k in keys:
                totals[k] += session_counts.get(k, 0)
        db["totals"] = totals

    def _save_db(self, db: dict) -> None:
        """Write the DB to loot_db.json atomically. fsync'd before rename so
        a power cut between tmp write and rename can't leave a zero-byte
        loot_db.json (the rename is atomic on the same filesystem)."""
        try:
            tmp = self._db_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(db, fh, indent=2)
                _fsync_file(fh)
            tmp.replace(self._db_path)
        except OSError as exc:
            log.error("Cannot save loot DB: %s", exc)

    def update_session_loot(self) -> None:
        """Rescan current session and update aggregate DB."""
        if not self._session_active:
            return
        self._db["sessions"][self._session_key] = self._scan_session_dir(self._session)
        self._recalc_totals(self._db)
        self._save_db(self._db)

    @property
    def loot_totals(self) -> dict:
        """Aggregate totals across all sessions, including cracked passwords."""
        totals = self._db.get("totals", {})
        if "cracked" not in totals:
            totals["cracked"] = self.cracked_count
        return totals

    @property
    def cracked_count(self) -> int:
        """Count of cracked passwords from WPA-sec potfile JSON."""
        if not hasattr(self, "_cracked_cache"):
            self._cracked_cache: int | None = None
        if self._cracked_cache is not None:
            return self._cracked_cache
        json_path = self._base / "passwords" / "wpasec_cracked.json"
        if json_path.is_file():
            try:
                with open(json_path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                self._cracked_cache = data.get("count", 0)
                return self._cracked_cache
            except (json.JSONDecodeError, OSError):
                pass
        self._cracked_cache = 0
        return 0

    def invalidate_cracked_cache(self) -> None:
        """Force reload of cracked count on next access."""
        self._cracked_cache = None

    # ------------------------------------------------------------------
    # Persistent XP
    # ------------------------------------------------------------------

    def load_xp(self) -> int:
        """Load persisted XP from loot_db.json."""
        return self._db.get("xp", 0)

    def save_xp(self, xp: int) -> None:
        """Persist current XP to loot_db.json."""
        if self._db.get("xp") != xp:
            self._db["xp"] = xp
            self._save_db(self._db)

    # ------------------------------------------------------------------
    # Persistent badges
    # ------------------------------------------------------------------

    def load_badges(self) -> set[str]:
        """Load earned badges from loot_db.json."""
        return set(self._db.get("badges", []))

    def save_badge(self, badge: str) -> None:
        """Add a badge and persist to loot_db.json."""
        badges = set(self._db.get("badges", []))
        if badge not in badges:
            badges.add(badge)
            self._db["badges"] = sorted(badges)
            self._save_db(self._db)

    # ------------------------------------------------------------------
    # Persistent mesh contacts
    # ------------------------------------------------------------------

    def load_contacts(self) -> dict[str, dict]:
        """Load MeshCore and Meshtastic contacts from loot_db.json.

        Returns dict keyed by node_id with fields:
        id, type, name, lat, lon, rssi, snr, last_seen, first_seen, note
        """
        return dict(self._db.get("mc_contacts", {}))

    def save_contact(self, node_id: str, data: dict) -> bool:
        """Save or update a mesh contact. Returns True if new contact."""
        contacts = self._db.setdefault("mc_contacts", {})
        is_new = node_id not in contacts
        if is_new:
            data.setdefault("first_seen", time.time())
            data.setdefault("note", "")
        else:
            # Preserve first_seen and note from existing
            data["first_seen"] = contacts[node_id].get("first_seen", time.time())
            data["note"] = contacts[node_id].get("note", "")
        contacts[node_id] = data
        self._save_db(self._db)
        return is_new

    def save_contact_note(self, node_id: str, note: str) -> None:
        """Update a saved mesh contact note."""
        contacts = self._db.setdefault("mc_contacts", {})
        if node_id in contacts:
            contacts[node_id]["note"] = note
            self._save_db(self._db)

    def delete_contact(self, node_id: str) -> None:
        """Remove a saved mesh contact from loot_db."""
        contacts = self._db.get("mc_contacts", {})
        if node_id in contacts:
            del contacts[node_id]
            self._save_db(self._db)

    def calculate_xp_from_loot(self) -> int:
        """Calculate XP from all historical loot data.

        Used for initial XP bootstrap when no XP has been saved yet.
        """
        t = self._db.get("totals", {})
        xp = 0
        xp += t.get("wardriving", 0) * 15       # WiFi networks
        xp += t.get("bt_devices", 0) * 10        # BLE devices
        xp += t.get("pcap", 0) * 200             # Handshake captures
        xp += t.get("et_captures", 0) * 150      # Evil Twin credentials
        xp += t.get("passwords", 0) * 150         # Portal passwords
        xp += self.cracked_count * 150             # Cracked passwords
        return xp

    def get_known_devices(self) -> tuple[set, set]:
        """Load all known BLE MACs and WiFi BSSIDs from all loot sessions.

        Returns (known_ble_macs, known_wifi_bssids).
        """
        import csv as _csv

        ble_macs: set[str] = set()
        wifi_bssids: set[str] = set()

        if not self._base.is_dir():
            return ble_macs, wifi_bssids

        for entry in self._base.iterdir():
            if not entry.is_dir() or not entry.name[0].isdigit():
                continue

            # WiFi BSSIDs from wardriving.csv
            wd = entry / "wardriving.csv"
            if wd.is_file():
                try:
                    with open(wd, "r", encoding="utf-8", errors="replace") as f:
                        reader = _csv.reader(f)
                        for row in reader:
                            if len(row) >= 1 and ":" in row[0]:
                                wifi_bssids.add(row[0].strip().upper())
                except Exception:
                    pass

            # BLE MACs from bt_devices.csv
            bt = entry / "bt_devices.csv"
            if bt.is_file():
                try:
                    with open(bt, "r", encoding="utf-8", errors="replace") as f:
                        reader = _csv.reader(f)
                        for row in reader:
                            if len(row) >= 1 and ":" in row[0] and row[0] != "mac":
                                ble_macs.add(row[0].strip().upper())
                except Exception:
                    pass

        return ble_macs, wifi_bssids

    # ------------------------------------------------------------------
    # Full serial log
    # ------------------------------------------------------------------

    def log_serial(self, line: str) -> Optional[str]:
        """Log one line and return the kind of any committed capture artifact."""
        if not self._serial_fh:
            return None
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        try:
            self._serial_fh.write(f"[{ts}] {line}\n")
            now = time.monotonic()
            if now - getattr(self, "_serial_last_flush", 0.0) >= 1.0:
                self._serial_fh.flush()
                self._serial_last_flush = now
        except OSError:
            pass

        # Check for handshake metadata in serial stream
        self._detect_handshake(line)
        # Check for pcap base64 data from start_handshake_serial
        return self._detect_pcap_stream(line)

    # ------------------------------------------------------------------
    # Handshake detection from serial stream
    # ------------------------------------------------------------------

    # Keywords that START handshake collection
    _HS_START_KW = ("message pair:", "message_pair:", "ANonce present")

    # Keywords that belong to a handshake block (keep collecting)
    _HS_RELATED_KW = (
        "message pair:", "message_pair:", "ANonce present", "SNonce present",
        "Key MIC", "AP MAC:", "STA MAC:", "EAPOL data:", "SSID:",
        "HANDSHAKE IS COMPLETE", "HANDSHAKE IS VALID",
        "Handshake #", "captured!", "Created ", "Failed ",
        "Cycle:", "networks captured", "attack cleanup",
        "cleanup complete", "task finished",
        "=====",  # separator lines
    )

    # Keywords that END handshake collection (save after this line)
    _HS_END_KW = ("task finished", "cleanup complete")

    def _detect_handshake(self, line: str) -> None:
        """Collect handshake metadata from serial and save when complete.

        Collects from 'message pair:' through 'task finished', saves ONCE.
        """
        stripped = line.strip()

        # Start collecting on handshake start indicators
        if not self._hs_collecting:
            if any(kw in stripped for kw in self._HS_START_KW):
                self._hs_collecting = True
                self._hs_buffer = [stripped]
            return

        # We are collecting — check if this line belongs to the block
        if any(kw in stripped for kw in self._HS_RELATED_KW) or not stripped:
            self._hs_buffer.append(stripped)
            # Check for end marker
            if any(kw in stripped for kw in self._HS_END_KW):
                self._save_handshake_buffer()
        else:
            # Unrelated line — save what we have and stop
            self._save_handshake_buffer()

    def _save_handshake_buffer(self) -> None:
        """Write collected handshake metadata to a file."""
        if not self._hs_buffer or not self._handshake_dir:
            self._hs_collecting = False
            self._hs_buffer = []
            return

        # Extract SSID and BSSID for filename
        ssid = "unknown"
        bssid = "unknown"
        for line in self._hs_buffer:
            if "SSID:" in line:
                parts = line.split("SSID:")
                if len(parts) > 1:
                    ssid = parts[1].strip().split()[0].strip(",")
            if "AP MAC:" in line:
                parts = line.split("AP MAC:")
                if len(parts) > 1:
                    bssid = parts[1].strip().replace(":", "")[:12]

        ts = datetime.now().strftime("%H%M%S")
        safe_ssid = "".join(c if c.isalnum() or c in "-_" else "_" for c in ssid)
        filename = f"{safe_ssid}_{bssid}_{ts}.txt"
        filepath = self._handshake_dir / filename

        try:
            with open(filepath, "w", encoding="utf-8") as fh:
                fh.write(f"# Handshake captured at {datetime.now().isoformat()}\n")
                fh.write(f"# SSID: {ssid}\n")
                fh.write(f"# BSSID: {bssid}\n")
                fh.write(self._gps_header_lines())
                fh.write("\n")
                for line in self._hs_buffer:
                    fh.write(line + "\n")
                _fsync_file(fh)
            log.info("Handshake saved: %s", filepath)
            self._save_gps_sidecar(filepath)
            self.update_session_loot()
        except OSError as exc:
            log.error("Cannot save handshake: %s", exc)

        self._hs_collecting = False
        self._hs_buffer = []

    # ------------------------------------------------------------------
    # PCAP base64 stream parser (start_handshake_serial output)
    # ------------------------------------------------------------------

    def _detect_pcap_stream(self, line: str) -> Optional[str]:
        """Parse base64-encoded pcap/hccapx blocks from serial stream.

        Triggered by start_handshake_serial firmware command which outputs:
            --- PCAP BEGIN ---
            <base64 lines>
            --- PCAP END ---
            PCAP_SIZE: <N>
            --- HCCAPX BEGIN ---
            <base64 lines>
            --- HCCAPX END ---
            SSID: <ssid>  AP: <bssid>
        """
        stripped = line.strip()

        # Firmware 1.7.9 opens a typed transaction before any binary block.
        # Reset an incomplete predecessor rather than allowing its bytes or
        # metadata to leak into this artifact.
        if stripped.startswith("CAPTURE_KIND:"):
            kind = stripped.partition(":")[2].strip()
            self._reset_pcap_stream()
            self._pcap_capture_kind = kind
            self._pcap_protocol_error = kind not in _CAPTURE_KINDS
            return

        if stripped.startswith("CAPTURE_FORMAT:"):
            capture_format = stripped.partition(":")[2].strip()
            if (self._pcap_capture_kind is None or self._pcap_b64_lines
                    or self._pcapng_b64_lines or self._hccapx_b64_lines
                    or capture_format != _CAPTURE_FORMAT_PCAPNG):
                self._pcap_protocol_error = True
            else:
                self._pcapng_required = True
            return

        # PCAP block
        if stripped == "--- PCAP BEGIN ---":
            # A legacy transaction has no CAPTURE_KIND. A new typed
            # transaction keeps the kind established immediately above.
            self._pcap_collecting = True
            self._pcap_b64_lines = []
            self._pcapng_collecting = False
            self._pcapng_b64_lines = []
            self._hccapx_collecting = False
            self._hccapx_b64_lines = []
            self._pcap_expected_size = None
            self._pcapng_expected_size = None
            return

        if self._pcap_collecting:
            if stripped == "--- PCAP END ---":
                self._pcap_collecting = False
            else:
                # Collect only valid base64 chars
                clean = stripped.replace(" ", "")
                if clean:
                    self._pcap_b64_lines.append(clean)
            return

        if stripped.startswith("PCAP_SIZE:"):
            value = stripped.partition(":")[2].strip()
            if not value.isdecimal():
                self._pcap_protocol_error = True
            else:
                size = int(value)
                self._pcap_expected_size = size
                if self._pcap_capture_kind is not None and not 24 < size <= _TARGET_PCAP_MAX:
                    self._pcap_protocol_error = True
            return

        # PCAPNG block (firmware 1.7.12+)
        if stripped == "--- PCAPNG BEGIN ---":
            self._pcapng_collecting = True
            self._pcapng_b64_lines = []
            self._pcapng_expected_size = None
            if self._pcap_capture_kind is None:
                self._pcap_protocol_error = True
            return

        if self._pcapng_collecting:
            if stripped == "--- PCAPNG END ---":
                self._pcapng_collecting = False
            else:
                clean = stripped.replace(" ", "")
                if clean:
                    self._pcapng_b64_lines.append(clean)
            return

        if stripped.startswith("PCAPNG_SIZE:"):
            value = stripped.partition(":")[2].strip()
            if not value.isdecimal():
                self._pcap_protocol_error = True
            else:
                size = int(value)
                self._pcapng_expected_size = size
                if not 28 < size <= _TARGET_PCAPNG_MAX:
                    self._pcap_protocol_error = True
            return

        # HCCAPX block
        if stripped == "--- HCCAPX BEGIN ---":
            self._hccapx_collecting = True
            self._hccapx_b64_lines = []
            if self._pcap_capture_kind in ("PMKID", "PARTIAL"):
                self._pcap_protocol_error = True
            return

        if self._hccapx_collecting:
            if stripped == "--- HCCAPX END ---":
                self._hccapx_collecting = False
            else:
                clean = stripped.replace(" ", "")
                if clean:
                    self._hccapx_b64_lines.append(clean)
            return

        # Metadata is the commit record. Match the final canonical MAC at the
        # end of the line so an SSID containing the text "AP:" cannot replace
        # the BSSID or introduce path components into the output filename.
        metadata = _PCAP_META_RE.fullmatch(stripped)
        if metadata:
            self._pcap_meta_ssid = metadata.group("ssid").strip()
            self._pcap_meta_bssid = metadata.group("bssid").replace(":", "").upper()
            # The metadata line commits either a modern PCAPNG transaction
            # or a legacy PCAP transaction.
            if self._pcapng_b64_lines or self._pcap_b64_lines:
                kind = self._pcap_capture_kind or "LEGACY"
                if self._save_pcap_from_b64():
                    return kind
            return None
        if stripped.startswith("SSID:"):
            # A malformed/split commit record is not a safe reason to name and
            # save the artifact. A later ordinary line may still invoke the
            # legacy unknown-metadata fallback and preserve its bytes.
            return

        # Fallback: if we got hccapx end and pcap is ready, save after short wait
        # (in case firmware doesn't print SSID/AP line)
        if (self._pcap_capture_kind is None and self._pcap_b64_lines
                and self._hccapx_b64_lines and not self._hccapx_collecting):
            # Check if this is an unrelated line that signals end of block
            if not any(c in stripped for c in ("BEGIN", "END", "SIZE:", "PCAP", "HCCAPX")):
                if self._save_pcap_from_b64():
                    return "LEGACY"
        return None

    def _save_pcap_from_b64(self) -> bool:
        """Decode/save a capture transaction and report whether it committed."""
        if (not self._handshake_dir
                or not (self._pcapng_b64_lines or self._pcap_b64_lines)):
            self._reset_pcap_stream()
            return False


        # Validate the complete transaction before creating either file. The
        # strict checks apply to the typed 1.7.9 protocol; legacy captures keep
        # their historical optional-size/optional-HCCAPX behavior.
        try:
            pcap_data = (base64.b64decode("".join(self._pcap_b64_lines), validate=True)
                         if self._pcap_b64_lines else None)
            pcapng_data = (base64.b64decode("".join(self._pcapng_b64_lines), validate=True)
                            if self._pcapng_b64_lines else None)
            hccapx_data = (base64.b64decode("".join(self._hccapx_b64_lines), validate=True)
                            if self._hccapx_b64_lines else None)
            if pcapng_data is not None:
                if not validate_pcapng(pcapng_data).packets:
                    raise ValueError("PCAPNG contains no packets")
                pcapng_data = rebase_boot_timestamps(pcapng_data)
        except (ValueError, TypeError, binascii.Error) as exc:
            log.error("Cannot decode serial capture: %s", exc)
            self._reset_pcap_stream()
            return False
        if self._pcap_capture_kind is not None:
            valid = (
                not self._pcap_protocol_error
                and ((self._pcapng_required
                      and pcap_data is None
                      and pcapng_data is not None
                      and self._pcapng_expected_size is not None
                      and len(pcapng_data) == self._pcapng_expected_size
                      and len(pcapng_data) <= _TARGET_PCAPNG_MAX)
                     or (not self._pcapng_required
                         and pcap_data is not None
                         and self._pcap_expected_size is not None
                         and len(pcap_data) == self._pcap_expected_size
                         and 24 < len(pcap_data) <= _TARGET_PCAP_MAX
                         and pcapng_data is None))
                and ((self._pcap_capture_kind == "VALID" and hccapx_data is not None
                      and len(hccapx_data) == _HCCAPX_SIZE)
                     or (self._pcap_capture_kind in ("PMKID", "PARTIAL")
                         and hccapx_data is None))
            )
            if not valid:
                log.error("Rejected incomplete or inconsistent typed serial capture")
                self._reset_pcap_stream()
                return False
        elif (self._pcap_expected_size is not None
              and (pcap_data is None or len(pcap_data) != self._pcap_expected_size)):
            log.error("Rejected serial PCAP with mismatched declared size")
            self._reset_pcap_stream()
            return False

        ts = datetime.now().strftime("%H%M%S")
        safe_ssid = "".join(
            c if c.isalnum() or c in "-_" else "_"
            for c in self._pcap_meta_ssid
        )[:64] or "unknown"
        safe_bssid = (self._pcap_meta_bssid.upper()
                       if re.fullmatch(r"[0-9A-Fa-f]{12}", self._pcap_meta_bssid)
                       else "unknown")
        base_name = f"{safe_ssid}_{safe_bssid}_{ts}"

        # Save classic PCAP only when an older firmware transaction supplied it.
        pcap_saved = pcap_data is None
        if pcap_data is not None:
            try:
                pcap_path = self._handshake_dir / f"{base_name}.pcap"
                with open(pcap_path, "wb") as fh:
                    fh.write(pcap_data)
                    _fsync_file(fh)
                pcap_saved = True
                log.info("Legacy PCAP saved: %s (%d bytes)", pcap_path,
                         len(pcap_data))
                self._save_gps_sidecar(pcap_path)
            except Exception as exc:
                log.error("Cannot save legacy PCAP: %s", exc)

        # Save metadata-rich .pcapng when supplied by modern firmware.
        pcapng_saved = pcapng_data is None
        if pcapng_data is not None:
            try:
                pcapng_path = self._handshake_dir / f"{base_name}.pcapng"
                with open(pcapng_path, "wb") as fh:
                    fh.write(pcapng_data)
                    _fsync_file(fh)
                pcapng_saved = True
                log.info("PCAPNG saved: %s (%d bytes)", pcapng_path,
                         len(pcapng_data))
                self._save_gps_sidecar(pcapng_path)
            except Exception as exc:
                log.error("Cannot save PCAPNG: %s", exc)

        # Save .hccapx (if present) — fsync'd
        hccapx_saved = hccapx_data is None
        if hccapx_data is not None:
            try:
                hccapx_path = self._handshake_dir / f"{base_name}.hccapx"
                with open(hccapx_path, "wb") as fh:
                    fh.write(hccapx_data)
                    _fsync_file(fh)
                hccapx_saved = True
                log.info("HCCAPX saved: %s (%d bytes)",
                         hccapx_path, len(hccapx_data))
                self._save_gps_sidecar(hccapx_path)
                # Generate .22000 from complete handshakes
                self._try_generate_22000(hccapx_path)
            except Exception as exc:
                log.error("Cannot save HCCAPX: %s", exc)

        # Reset state and update DB
        self._reset_pcap_stream()
        self.update_session_loot()
        return pcap_saved and pcapng_saved and hccapx_saved

    def _reset_pcap_stream(self) -> None:
        self._pcap_collecting = False
        self._pcap_b64_lines = []
        self._pcapng_collecting = False
        self._pcapng_b64_lines = []
        self._hccapx_collecting = False
        self._hccapx_b64_lines = []
        self._pcap_meta_ssid = "unknown"
        self._pcap_meta_bssid = "unknown"
        self._pcap_capture_kind = None
        self._pcap_expected_size = None
        self._pcapng_expected_size = None
        self._pcapng_required = False
        self._pcap_protocol_error = False

    # ------------------------------------------------------------------
    # GPS sidecar (Pwnagotchi-compatible .gps.json)
    # ------------------------------------------------------------------

    def _save_gps_sidecar(self, base_path: Path) -> None:
        """Write a .gps.json sidecar alongside a capture file.

        Creates e.g. MyWiFi_AABB_143022.pcapng.gps.json with raw GPS fix.
        Loot always contains full (unmasked) data.
        """
        if not self._gps or not self._gps.available:
            return
        fix = self._gps.fix
        if not fix.valid:
            return
        geo_path = base_path.parent / (base_path.name + ".gps.json")
        try:
            data = {
                "Latitude": round(fix.latitude, 7),
                "Longitude": round(fix.longitude, 7),
                "Altitude": round(fix.altitude, 1),
                "Date": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "Satellites": fix.satellites,
                "HDOP": round(fix.hdop, 1),
            }
            with open(geo_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            log.info("GPS sidecar: %s", geo_path)
        except Exception as exc:
            log.error("Cannot save GPS sidecar: %s", exc)

    def _gps_header_lines(self) -> str:
        """Return GPS header lines for .txt handshake files, or empty string."""
        if not self._gps or not self._gps.available:
            return ""
        fix = self._gps.fix
        if not fix.valid:
            return ""
        return (
            f"# GPS: {fix.latitude:.7f}, {fix.longitude:.7f}\n"
            f"# Alt: {fix.altitude:.1f}m  Sat: {fix.satellites}  HDOP: {fix.hdop:.1f}\n"
        )

    # ------------------------------------------------------------------
    # HC22000 generation
    # ------------------------------------------------------------------

    def generate_22000(self, hccapx_path: Path) -> None:
        """Convert a validated HCCAPX written outside this class (managed C5
        jobs) and refresh the session counters."""
        self._try_generate_22000(hccapx_path)
        self.update_session_loot()

    def _try_generate_22000(self, hccapx_path: Path) -> None:
        """Generate a .22000 file from an HCCAPX if the handshake is complete."""
        from .hc22000 import convert_hccapx_to_22000

        gps_fix = None
        if self._gps and self._gps.available:
            gps_fix = self._gps.fix
        convert_hccapx_to_22000(hccapx_path, gps_fix=gps_fix)

    # ------------------------------------------------------------------
    # Scan results
    # ------------------------------------------------------------------

    # WiGLE AuthMode mapping
    _AUTH_MAP: dict[str, str] = {
        "OPEN": "[ESS]",
        "WEP": "[WEP][ESS]",
        "WPA": "[WPA-PSK-CCMP+TKIP][ESS]",
        "WPA2": "[WPA2-PSK-CCMP][ESS]",
        "WPA3": "[WPA3-SAE-CCMP][ESS]",
        "WPA/WPA2": "[WPA-PSK-CCMP+TKIP][WPA2-PSK-CCMP][ESS]",
        "WPA2/WPA3": "[WPA2-PSK-CCMP][WPA3-SAE-CCMP][ESS]",
    }

    _WIGLE_PRE_HEADER = (
        "WigleWifi-1.6,appRelease=WatchDogsGo,model=uConsole,"
        "release=1.0,device=WatchDogsGo,display=Pyxel,board=ESP32,"
        "brand=LOCOSP,star=Sol,body=3,subBody=0\n"
    )
    _WIGLE_FIELDS = ("MAC", "SSID", "AuthMode", "FirstSeen", "Channel", "Frequency",
                     "RSSI", "CurrentLatitude", "CurrentLongitude", "AltitudeMeters",
                     "AccuracyMeters", "RCOIs", "MfgrId", "Type")
    _WIGLE_HEADER = ",".join(_WIGLE_FIELDS) + "\n"

    def _wigle_auth(self, auth: str) -> str:
        """Convert ESP32 auth string to WiGLE AuthMode format."""
        return self._AUTH_MAP.get(auth.strip(), f"[{auth}][ESS]")

    def _save_wardrive_row(self, mac, name, auth, channel, rssi, kind,
                           observation_fix="current", observed_at=None,
                           frequency="", append=False):
        if not self._session_active or not mac:
            return False
        if observation_fix == "current":
            fix = self._gps.fix if self._gps and self._gps.available else None
        elif observation_fix is None:
            return False  # explicit unknown location: never fabricate a geotag
        else:
            from types import SimpleNamespace
            fix = SimpleNamespace(**observation_fix)
        lat = lon = alt = accuracy = 0.0
        if fix and fix.valid:
            lat, lon = round(fix.latitude, 7), round(fix.longitude, 7)
            alt = round(fix.altitude, 1)
            accuracy = round(fix.hdop * 5, 1) if fix.hdop < 99 else 0.0
        instant = datetime.fromtimestamp(observed_at, timezone.utc) if observed_at is not None else datetime.now(timezone.utc)
        ts = instant.strftime("%Y-%m-%d %H:%M:%S")
        try:
            rssi = int(rssi)
            row = dict(zip(self._WIGLE_FIELDS,
                (mac, name, auth, ts, channel, frequency, rssi, lat, lon, alt,
                 accuracy, "", "", kind)))
            self._ensure_scan_loot_state()
            with self._scan_loot_lock:
                self._load_wardrive_rows_locked()
                index = None if append else self._wardrive_index.get(
                    (kind, mac.upper()))
                if index is not None:
                    old = self._wardrive_rows[index]
                    try:
                        if rssi <= int(old.get("RSSI", -1000)):
                            return False
                    except ValueError:
                        pass
                    row["FirstSeen"] = old.get("FirstSeen", ts)
                    self._wardrive_rows[index] = row
                else:
                    index = len(self._wardrive_rows)
                    self._wardrive_rows.append(row)
                    if not append:
                        self._wardrive_index[(kind, mac.upper())] = index
                self._wardrive_revision += 1
            self._queue_scan_loot_write()
            return True
        except (OSError, ValueError) as exc:
            log.error("Cannot save wardriving observation: %s", exc)
            return False

    def save_wardriving_network(self, network: Network, *,
                               observation_fix="current", observed_at=None) -> bool:
        return self._save_wardrive_row(network.bssid, network.ssid,
            self._wigle_auth(network.auth), network.channel, network.rssi, "WIFI",
            observation_fix, observed_at)

    def save_wardriving_bt(self, mac: str, rssi: int, name: str, *,
                         observation_fix="current", observed_at=None) -> bool:
        return self._save_wardrive_row(mac, name, "[BLE]", "", rssi, "BLE",
                                      observation_fix, observed_at)

    def save_wardriving_cell(self, cell, *, observation_fix="current", observed_at=None) -> bool:
        """Append one WiGLE-compatible cellular location observation."""
        kind = str(cell.get("technology", "")).upper()
        if kind not in ("GSM", "WCDMA", "LTE", "NR"):
            return False
        signal = cell.get("signal_dbm")
        if signal is None:
            return False
        saved = self._save_wardrive_row(
            cell.get("identity"), cell.get("operator_id", ""), kind,
            cell.get("channel") if cell.get("channel") is not None else "",
            round(float(signal)), kind, observation_fix, observed_at,
            frequency=cell.get("frequency") or "", append=True)
        if saved:
            entry = dict(cell, observed_at=observed_at, fix=observation_fix)
            line = json.dumps(entry, separators=(",", ":")) + "\n"
            self._ensure_scan_loot_state()
            with self._scan_loot_lock:
                self._cell_diagnostic_lines.append(line)
            self._queue_scan_loot_write()
        return saved

    def save_scan_results(self, networks: List[Network]) -> None:
        """Save scan results as CSV. fsync'd."""
        if not self._session_active or not networks:
            return
        filepath = self._session / "scan_results.csv"
        try:
            with open(filepath, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["#", "SSID", "BSSID", "Channel", "Auth",
                                 "RSSI", "Band", "Vendor"])
                for n in networks:
                    writer.writerow([
                        n.index, n.ssid, n.bssid, n.channel,
                        n.auth, n.rssi, n.band, n.vendor,
                    ])
                _fsync_file(fh)
            log.info("Scan results saved: %d networks", len(networks))
        except OSError as exc:
            log.error("Cannot save scan results: %s", exc)

    # ------------------------------------------------------------------
    # Sniffer results
    # ------------------------------------------------------------------

    def save_sniffer_aps(self, aps: List[SnifferAP]) -> None:
        """Save sniffer AP results as CSV. fsync'd."""
        if not self._session_active or not aps:
            return
        filepath = self._session / "sniffer_aps.csv"
        try:
            with open(filepath, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow([
                    "BSSID", "SSID", "Channel", "Clients", "Packets",
                    "Probe_Requesters", "Client_MACs",
                ])
                for ap in aps:
                    writer.writerow([
                        ap.bssid, ap.ssid, ap.channel, ap.client_count,
                        ap.packet_count, ap.probe_count,
                        ";".join(ap.clients),
                    ])
                _fsync_file(fh)
            log.info("Sniffer APs saved: %d", len(aps))
        except OSError as exc:
            log.error("Cannot save sniffer APs: %s", exc)

    def save_sniffer_probes(self, probes: List[ProbeEntry]) -> None:
        """Save probe requests as CSV. fsync'd."""
        if not self._session_active or not probes:
            return
        filepath = self._session / "sniffer_probes.csv"
        try:
            with open(filepath, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["SSID", "MAC", "RSSI"])
                for p in probes:
                    writer.writerow([p.ssid, p.mac, p.rssi])
                _fsync_file(fh)
            log.info("Sniffer probes saved: %d", len(probes))
        except OSError as exc:
            log.error("Cannot save sniffer probes: %s", exc)

    # ------------------------------------------------------------------
    # Portal
    # ------------------------------------------------------------------

    def save_portal_event(self, line: str) -> None:
        """Append a portal password/form submission line. fsync'd — this is
        captured-credential data we can't afford to lose on power failure."""
        if not self._session_active:
            return
        filepath = self._session / "portal_passwords.log"
        ts = datetime.now().strftime("%H:%M:%S")
        _sync_append(filepath, f"[{ts}] {line}\n")
        self.update_session_loot()

    # ------------------------------------------------------------------
    # Evil Twin
    # ------------------------------------------------------------------

    def save_evil_twin_event(self, line: str) -> None:
        """Append an evil twin capture line. fsync'd — captured credentials."""
        if not self._session_active:
            return
        filepath = self._session / "evil_twin_capture.log"
        ts = datetime.now().strftime("%H:%M:%S")
        _sync_append(filepath, f"[{ts}] {line}\n")
        self.update_session_loot()

    # ------------------------------------------------------------------
    # Attack events
    # ------------------------------------------------------------------

    def log_attack_event(self, event: str) -> None:
        """Log attack start/stop/result events. fsync'd."""
        if not self._session_active:
            return
        filepath = self._session / "attacks.log"
        ts = datetime.now().strftime("%H:%M:%S")
        _sync_append(filepath, f"[{ts}] {event}\n")

    # ------------------------------------------------------------------
    # MeshCore
    # ------------------------------------------------------------------

    def save_meshcore_node(self, node_id: str, node_type: str, name: str,
                           lat: float, lon: float, rssi: float, snr: float,
                           public_key: str = "", path_hops: int = 0) -> None:
        """Append node to meshcore_nodes.csv (dedup by node_id). fsync'd."""
        if not self._session_active:
            return
        path = self._session / "meshcore_nodes.csv"
        try:
            columns = [
                "timestamp", "node_id", "type", "name", "lat", "lon",
                "rssi", "snr", "public_key", "path_hops"]
            if path.is_file():
                existing = path.read_text(encoding="utf-8")
                if f",{node_id}," in existing:
                    return  # already known
                # Match an older session's existing columns rather than
                # appending extra values under its shorter header.
                header = existing.splitlines()[0] if existing else ""
                columns = header.split(",") if header else columns
            else:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(",".join(columns) + "\n")
                    _fsync_file(fh)
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8", newline="") as fh:
                try:
                    hops = max(0, int(path_hops or 0))
                except (TypeError, ValueError):
                    hops = 0
                values = {
                    "timestamp": ts, "node_id": node_id, "type": node_type,
                    "name": name, "lat": lat, "lon": lon, "rssi": rssi,
                    "snr": snr, "public_key": public_key,
                    "path_hops": hops,
                }
                csv.writer(fh).writerow([values.get(column, "")
                                         for column in columns])
                _fsync_file(fh)
            self.update_session_loot()
        except OSError:
            pass

    def save_meshcore_message(self, channel: str, message: str, rssi: float) -> None:
        """Append message to meshcore_messages.log. fsync'd."""
        if not self._session_active:
            return
        path = self._session / "meshcore_messages.log"
        ts = datetime.now().strftime("%H:%M:%S")
        _sync_append(path, f"[{ts}] [{channel}] {message} (RSSI:{rssi})\n")
        self.update_session_loot()

    def save_meshtastic_node(
            self, node_id: str, name: str, node_lat: float, node_lon: float,
            rssi: float, snr: float, path_hops: int,
            observed_lat: float, observed_lon: float,
            hardware: str = "") -> None:
        """Append one Meshtastic node per session with node and heard GPS."""
        if not self._session_active or not node_id:
            return
        path = self._session / "meshtastic_nodes.csv"
        try:
            if path.is_file():
                existing = path.read_text(encoding="utf-8")
                if f",{node_id}," in existing:
                    return
            else:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(
                        "timestamp,node_id,name,node_lat,node_lon,rssi,snr,"
                        "path_hops,observed_lat,observed_lon,hardware\n")
                    _fsync_file(fh)
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh).writerow([
                    ts, node_id, name, node_lat, node_lon, rssi, snr,
                    max(0, int(path_hops or 0)), observed_lat, observed_lon,
                    hardware])
                _fsync_file(fh)
            self.update_session_loot()
        except (OSError, TypeError, ValueError):
            pass

    def save_meshtastic_message(self, channel: str, sender: str,
                                message: str, rssi: float) -> None:
        """Append a received Meshtastic text message to the active session."""
        if not self._session_active:
            return
        path = self._session / "meshtastic_messages.log"
        ts = datetime.now().strftime("%H:%M:%S")
        _sync_append(
            path, f"[{ts}] [ch:{channel}] {sender}: {message} (RSSI:{rssi})\n")
        self.update_session_loot()

    # ------------------------------------------------------------------
    # Reticulum / LXMF
    # ------------------------------------------------------------------

    def save_reticulum_contact(self, contact: dict, observed_lat: float,
                               observed_lon: float) -> None:
        """Persist one LXMF delivery announce per destination and session."""
        if not self._session_active:
            return
        destination = str(contact.get("destination_hash") or
                          contact.get("address") or "")
        if not re.fullmatch(r"[0-9a-f]{32}", destination):
            return
        path = self._session / "reticulum_contacts.csv"
        try:
            if path.is_file():
                with open(path, newline="", encoding="utf-8") as fh:
                    if any(row.get("destination_hash") == destination
                           for row in csv.DictReader(fh)):
                        return
            else:
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    csv.writer(fh).writerow([
                        "timestamp", "destination_hash", "display_name",
                        "hops", "rssi", "snr", "observer_lat",
                        "observer_lon"])
                    _fsync_file(fh)
            timestamp = datetime.now(timezone.utc).isoformat()
            rssi = contact.get("rssi")
            snr = contact.get("snr")
            with open(path, "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh).writerow([
                    timestamp, destination,
                    str(contact.get("name") or "")[:64],
                    max(0, int(contact.get("hops") or 0)),
                    "" if rssi is None else rssi,
                    "" if snr is None else snr,
                    float(observed_lat or 0.0), float(observed_lon or 0.0),
                ])
                _fsync_file(fh)
            self.update_session_loot()
        except (OSError, TypeError, ValueError):
            pass

    def save_reticulum_message(self, message: dict) -> None:
        """Append plaintext LXMF messages and delivery transitions."""
        if not self._session_active:
            return
        timestamp = message.get("timestamp") or time.time()
        try:
            timestamp = datetime.fromtimestamp(
                float(timestamp), timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            timestamp = datetime.now(timezone.utc).isoformat()
        direction = str(message.get("direction") or "out")[:8]
        peer = str(message.get("peer_hash") or
                   message.get("peer_name") or "?")[:64]
        state = str(message.get("state") or "queued")[:16]
        message_hash = str(message.get("message_hash") or "")[:128]
        text = str(message.get("text") or "").replace("\r", " ").replace(
            "\n", " ").replace("\x00", "")
        correlation = str(message.get("correlation_id") or "")[:64]
        line = json.dumps({
            "timestamp": timestamp, "direction": direction, "peer": peer,
            "state": state, "message_hash": message_hash,
            "correlation_id": correlation, "text": text,
        }, ensure_ascii=False, sort_keys=True)
        _sync_append(self._session / "reticulum_messages.log", line + "\n")
        self.update_session_loot()

    # ------------------------------------------------------------------
    # Bluetooth
    # ------------------------------------------------------------------

    def save_bt_device(self, mac: str, rssi: int, name: str,
                       is_airtag: bool, is_smarttag: bool, *,
                       observation_fix="current", observed_at=None) -> None:
        """Save BLE inventory with explicit observation GPS when provided."""
        if not self._session_active:
            return
        lat = lon = ""
        if observation_fix == "current":
            fix = self._gps.fix if self._gps and self._gps.available else None
        elif observation_fix:
            from types import SimpleNamespace
            fix = SimpleNamespace(**observation_fix)
        else:
            fix = None
        if fix and fix.valid:
            lat, lon = round(fix.latitude, 7), round(fix.longitude, 7)
        ts = datetime.fromtimestamp(observed_at).isoformat(timespec="seconds") if observed_at is not None else datetime.now().isoformat(timespec="seconds")
        self._ensure_scan_loot_state()
        with self._scan_loot_lock:
            self._load_bt_rows_locked()
            identity = mac.upper()
            if identity in self._bt_index:
                return
            self._bt_index.add(identity)
            self._bt_rows.append({
                "timestamp": ts, "mac": mac, "rssi": rssi, "name": name,
                "airtag": is_airtag, "smarttag": is_smarttag,
                "lat": lat, "lon": lon,
            })
            self._bt_revision += 1
        self._queue_scan_loot_write()

    def save_bt_airtag_event(self, airtags: int, smarttags: int) -> None:
        """Log an AirTag scanner detection event. fsync'd."""
        if not self._session_active:
            return
        path = self._session / "bt_airtag.log"
        ts = datetime.now().strftime("%H:%M:%S")
        _sync_append(path, f"[{ts}] AirTags:{airtags} | SmartTags:{smarttags}\n")
        self.update_session_loot()

    def save_adsb_aircraft(self, icao: str, callsign: str = "",
                           lat: float = 0.0, lon: float = 0.0,
                           alt_ft: int = 0, speed_kt: int = 0,
                           heading: int = 0) -> None:
        """Append an ADS-B aircraft to adsb_aircraft.csv (dedup by ICAO). fsync'd."""
        if not self._session_active or not icao:
            return
        path = self._session / "adsb_aircraft.csv"
        if path.is_file():
            try:
                existing = path.read_text(encoding="utf-8")
            except OSError:
                existing = ""
            if f",{icao}," in existing or f"\n{icao}," in existing:
                return  # already recorded this session
        else:
            _sync_write(path, "timestamp,icao,callsign,lat,lon,alt_ft,speed_kt,heading\n")
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        _sync_append(
            path,
            f"{ts},{icao},{callsign or ''},"
            f"{round(lat, 7)},{round(lon, 7)},"
            f"{alt_ft},{speed_kt},{heading}\n")
        self.update_session_loot()

    # ------------------------------------------------------------------
    # GPS point collection (for Map tab)
    # ------------------------------------------------------------------

    _gps_points_cache: list[dict] | None = None
    _gps_points_ts: float = 0.0

    def get_gps_points(self) -> list[dict]:
        """Collect all GPS-tagged loot across all sessions.

        Returns one strongest observation per Wi-Fi/BLE/cell identity.  Source
        files and aggregate loot counts remain observation-complete; this
        deduplication is only for the map model.
        Cached for 30 seconds to avoid excessive FS scans.
        """
        now = time.monotonic()
        if self._gps_points_cache is not None and now - self._gps_points_ts < 30.0:
            return self._gps_points_cache

        winners: dict[tuple[str, str], tuple[float, int, dict]] = {}
        anonymous: list[tuple[int, dict]] = []
        source_order = 0

        def add_point(point: dict, identity_kind: str, identity: str):
            nonlocal source_order
            source_order += 1
            identity = str(identity or "").strip().upper()
            if not identity:
                anonymous.append((source_order, point))
                return
            try:
                signal = float(point.get("rssi", ""))
            except (TypeError, ValueError):
                signal = float("-inf")
            key = (identity_kind, identity)
            previous = winners.get(key)
            if previous is None or (signal, source_order) >= previous[:2]:
                winners[key] = (signal, source_order, point)

        if not self._base.is_dir():
            self._gps_points_cache = []
            self._gps_points_ts = now
            return self._gps_points_cache

        # Session directory names are timestamped, so sorted traversal makes a
        # later session the deterministic winner when RSSI values tie.
        for session_dir in sorted(self._base.iterdir()):
            if not session_dir.is_dir():
                continue

            # Wardriving CSV (WiGLE format)
            wd_file = session_dir / "wardriving.csv"
            if wd_file.is_file():
                try:
                    with open(wd_file, "r", encoding="utf-8", newline="") as fh:
                        next(fh, None)
                        for row in csv.DictReader(fh):
                            try:
                                lat = float(row.get("CurrentLatitude", 0))
                                lon = float(row.get("CurrentLongitude", 0))
                                if lat == 0.0 and lon == 0.0:
                                    continue
                                raw_type = row.get("Type", "WIFI").upper()
                                ptype = "bt" if raw_type in ("BT", "BLE") else "cell" if raw_type in ("GSM", "WCDMA", "LTE", "NR") else "wifi"
                                point = {"lat":lat, "lon":lon, "type":ptype,
                                    "label":row.get("SSID") or row.get("MAC", "?"),
                                    "bssid":row.get("MAC", ""), "auth":row.get("AuthMode", ""),
                                    "rssi":row.get("RSSI", ""), "channel":row.get("Channel", "")}
                                add_point(point, raw_type, row.get("MAC", ""))
                            except (ValueError, TypeError):
                                pass
                except OSError:
                    pass

            # BT devices CSV (only WiFi + BT on map, no handshake/meshcore)
            bt_file = session_dir / "bt_devices.csv"
            if bt_file.is_file():
                try:
                    with open(bt_file, "r", encoding="utf-8") as fh:
                        reader = csv.DictReader(fh)
                        for row in reader:
                            try:
                                lat = float(row.get("lat", 0))
                                lon = float(row.get("lon", 0))
                                if lat != 0.0 or lon != 0.0:
                                    point = {
                                        "lat": lat, "lon": lon,
                                        "type": "bt",
                                        "label": row.get("name", row.get("mac", "?")),
                                        "bssid": row.get("mac", ""),
                                        "auth": "[BLE]",
                                        "rssi": row.get("rssi", ""),
                                        "channel": "",
                                    }
                                    add_point(point, "BLE", row.get("mac", ""))
                            except (ValueError, TypeError):
                                pass
                except OSError:
                    pass

        # Sort by the winning observation's source order so callers can retain
        # a bounded newest-first display window without changing stored loot.
        ordered = [(entry[1], entry[2]) for entry in winners.values()]
        ordered.extend(anonymous)
        ordered.sort(key=lambda entry: entry[0])
        self._gps_points_cache = [point for _order, point in ordered]
        self._gps_points_ts = now
        return self._gps_points_cache

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close file handles, write session summary, and update loot DB."""
        # Stop scan persistence first. Its final pass drains all accepted
        # observations before the session summary and DB totals are computed.
        if hasattr(self, "_scan_loot_thread"):
            self._scan_loot_stop = True
            self._scan_loot_event.set()
            self._scan_loot_thread.join(timeout=5)

        # Stop background sync thread before closing the handle it touches.
        self._backup_stop = True
        self.flush_all()

        if self._serial_fh:
            try:
                self._serial_fh.close()
            except OSError:
                pass
            self._serial_fh = None

        # Write session summary
        if self._session_active:
            try:
                summary = self._session / "session_info.txt"
                with open(summary, "w", encoding="utf-8") as fh:
                    fh.write(f"Session ended: {datetime.now().isoformat()}\n")
                    counts = self._scan_session_dir(self._session)
                    fh.write(
                        "Reticulum contacts: "
                        f"{counts.get('rns_contacts', 0)}\n")
                    fh.write(
                        "Reticulum message/state records: "
                        f"{counts.get('rns_messages', 0)}\n")
                    # List files in session
                    for f in sorted(self._session.rglob("*")):
                        if f.is_file() and f.name != "session_info.txt":
                            size = f.stat().st_size
                            fh.write(f"  {f.relative_to(self._session)} "
                                     f"({size} bytes)\n")
                    _fsync_file(fh)
            except OSError:
                pass

            # Final DB update + one last OS sync so every file on the card
            # reflects our final state.
            self.update_session_loot()
            try:
                os.sync()
            except AttributeError:
                pass
