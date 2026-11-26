"""Captures written by managed C5 jobs must be found, counted and uploadable.

Managed jobs write below ``handshakes/<device>/<boot>/<job>/`` instead of
directly into ``handshakes/``; every consumer used to look one level deep.
"""

from pathlib import Path
from unittest.mock import Mock

from watchdogs import upload_manager
from watchdogs.handshake_files import (
    handshake_dirs, is_nested_capture, is_passive_evidence,
    iter_handshake_files)
from test_wardrive import loot  # noqa: F401  (pytest fixture)
from test_multi_device_integration import BOOTS, IDS, Harness, wire

PCAPNG = b"\x0a\x0d\x0d\x0a" + b"\0" * 100


def touch(path: Path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def managed(session: Path) -> Path:
    return session / "handshakes" / IDS[0] / BOOTS[0] / "job1"


def test_walk_helpers_cover_every_depth(tmp_path):
    session = tmp_path / "loot" / "2026-01-01_000000"
    top = touch(session / "handshakes" / "Lab.pcapng")
    deep = touch(managed(session) / "passive_1.pcapng")
    touch(session / "other" / "stray.pcapng")  # not under handshakes
    assert list(handshake_dirs(tmp_path / "loot")) == [session / "handshakes"]
    assert set(iter_handshake_files(session / "handshakes")) == {top, deep}
    assert not is_nested_capture(top) and is_nested_capture(deep)
    assert is_passive_evidence(deep) and not is_passive_evidence(top)


def test_upload_candidates_include_managed_captures(tmp_path):
    loot_dir = tmp_path / "loot"
    session = loot_dir / "s1"
    legacy = touch(session / "handshakes" / "Lab_02_120000.pcapng")
    legacy_old = touch(session / "handshakes" / "Old_02_120001.pcap")
    nested = touch(managed(session) / "passive_123.pcapng")
    nested_pcap = touch(managed(session) / "other.pcap")
    twin_pcap = touch(managed(session) / "twin.pcap")
    twin_ng = touch(managed(session) / "twin.pcapng")
    touch(managed(session) / "passive_123.jsonl")
    touch(managed(session) / "AABBCC-1122-7-abc.hccapx")
    touch(managed(session) / "AABBCC-1122-7-abc.22000")
    found = upload_manager._capture_candidates(loot_dir)
    assert set(found) == {legacy, legacy_old, nested, nested_pcap, twin_ng}
    assert twin_pcap not in found


def test_managed_captures_need_local_validation_but_legacy_do_not(
        tmp_path, monkeypatch):
    monkeypatch.setattr(upload_manager.shutil, "which", lambda _name: None)
    session = tmp_path / "loot" / "s1"
    legacy = touch(session / "handshakes" / "Lab_02_120000.pcapng", PCAPNG)
    nested = touch(managed(session) / "passive_1.pcapng", PCAPNG)
    assert upload_manager._capture_uploadable(legacy) == (True, "")
    ok, reason = upload_manager._capture_uploadable(nested)
    assert not ok and "hcxpcapngtool" in reason


def test_managed_capture_is_uploaded_end_to_end(tmp_path, monkeypatch):
    loot_dir = tmp_path / "loot"
    nested = touch(managed(loot_dir / "s1") / "passive_1.pcapng", PCAPNG)
    monkeypatch.setattr(
        upload_manager, "_capture_uploadable", lambda _path: (True, ""))
    uploaded = []
    monkeypatch.setattr(
        upload_manager, "upload_wpasec",
        lambda path: (uploaded.append(path) is None, "ok"))
    count, total, _message = upload_manager.upload_wpasec_all(loot_dir)
    assert (count, total) == (1, 1) and uploaded == [nested]


def test_loot_counts_validated_artifacts_but_not_passive_evidence(
        tmp_path, loot):
    session = tmp_path / "session"
    touch(session / "handshakes" / "Lab.pcapng")
    touch(session / "handshakes" / "Lab.hccapx")
    touch(session / "handshakes" / "Lab.22000")
    job = managed(session)
    touch(job / "passive_1.pcapng")          # evidence only: not a handshake
    touch(job / "passive_1.jsonl")
    touch(job / "AABBCC-1122-7-abc.hccapx")  # validated exchange
    touch(job / "AABBCC-1122-7-abc.22000")
    counts = loot._scan_session_dir(session)
    assert (counts["pcap"], counts["hccapx"], counts["hc22000"]) == (1, 2, 2)


def test_retroactive_22000_reaches_managed_exchanges(tmp_path, loot):
    session = tmp_path / "session"
    job = managed(session)
    missing = touch(job / "A-1-abc.hccapx")
    touch(job / "B-2-def.hccapx")
    touch(job / "B-2-def.22000")
    top = touch(session / "handshakes" / "Lab.hccapx")
    loot._try_generate_22000 = Mock()
    loot._retroactive_22000(session)
    converted = {call.args[0] for call in loot._try_generate_22000.call_args_list}
    assert converted == {missing, top}


def test_generate_22000_converts_then_refreshes_counters(tmp_path, loot):
    loot._try_generate_22000 = Mock()
    loot.update_session_loot = Mock()
    path = tmp_path / "x.hccapx"
    loot.generate_22000(path)
    loot._try_generate_22000.assert_called_once_with(path)
    loot.update_session_loot.assert_called_once_with()


def validated_exchange(h, monkeypatch, indexes=(0,)):
    group = h.runtime.groups[h.runtime.foreground]
    for index in indexes:
        h.start_ack(index)

    def artifact(_self, _frame):
        return {"bssid": "AA:BB:CC:DD:EE:01", "station": "AA:BB:CC:DD:EE:02",
                "replay": 7, "hccapx": b"artifact"}

    monkeypatch.setattr(
        "watchdogs.multi_device.ExchangeValidator.ingest", artifact)
    for index in indexes:
        packet = {"v": 3, "kind": "hs_packet", "device_id": IDS[index],
                  "boot_id": BOOTS[index], "session": group.tokens[IDS[index]],
                  "seq": 2, "packet": 1, "offset": 0, "total": 24,
                  "capture_ms": 123, "age_ms": 5, "channel": 6, "rssi": -45,
                  "data_hex": (bytes([index + 1]) * 24).hex()}
        h.emit(index, wire(packet))


def test_validated_managed_exchange_gets_a_22000_conversion(
        tmp_path, monkeypatch):
    h = Harness(tmp_path, loot=True)
    h.app.loot.generate_22000 = Mock()
    assert h.runtime.start("handshake")
    validated_exchange(h, monkeypatch, indexes=(0, 1))
    paths = [call.args[0] for call in h.app.loot.generate_22000.call_args_list]
    assert len(paths) == 2
    assert all(p.suffix == ".hccapx" and p.exists() for p in paths)
    assert {p.parts[-4] for p in paths} == set(IDS)


def test_conversion_failure_does_not_lose_the_capture(tmp_path, monkeypatch):
    h = Harness(tmp_path, loot=True)
    h.app.loot.generate_22000 = Mock(side_effect=RuntimeError("disk full"))
    assert h.runtime.start("handshake")
    validated_exchange(h, monkeypatch)
    assert list((tmp_path / "handshakes").rglob("*.hccapx"))
    assert any("conversion failed" in m for m in h.app.messages)
