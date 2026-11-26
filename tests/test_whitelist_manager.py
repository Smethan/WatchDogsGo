"""WhitelistManager persistence: no silent loss of protected devices."""

import json
import os
from types import SimpleNamespace as NS

import pytest

import watchdogs.app as appmod
from watchdogs.whitelist_manager import WhitelistManager
from test_wardrive import game, loot  # noqa: F401  (pytest fixtures)


def make(tmp_path):
    return WhitelistManager(tmp_path / "whitelist.json")


def macs(manager):
    return [entry.mac for entry in manager.entries]


def test_round_trip_persists_and_leaves_no_temp_files(tmp_path):
    wl = make(tmp_path)
    assert wl.add("wifi", "aa:bb:cc:dd:ee:01", "Home")
    assert wl.add("ble", "aa:bb:cc:dd:ee:02", "Wätch ✓")
    assert not wl.add("wifi", "AA:BB:CC:DD:EE:01", "dup")
    assert wl.save_error == ""

    again = make(tmp_path)
    assert macs(again) == ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"]
    assert again.entries[1].name == "Wätch ✓"
    assert again.is_blocked("aa:bb:cc:dd:ee:02")
    assert not (tmp_path / "whitelist.json.tmp").exists()
    assert again.load_error == ""


def test_interrupted_write_leaves_previous_file_intact(tmp_path, monkeypatch):
    wl = make(tmp_path)
    wl.add("wifi", "AA:BB:CC:DD:EE:01", "Home")
    good = (tmp_path / "whitelist.json").read_bytes()

    def crash(*_args, **_kwargs):
        raise OSError("power cut")

    monkeypatch.setattr(os, "replace", crash)
    assert wl.add("wifi", "AA:BB:CC:DD:EE:02", "Office")
    assert "power cut" in wl.save_error
    monkeypatch.undo()

    # The truncating open("w") of the old code would have destroyed this.
    assert (tmp_path / "whitelist.json").read_bytes() == good
    assert not (tmp_path / "whitelist.json.tmp").exists()
    assert macs(make(tmp_path)) == ["AA:BB:CC:DD:EE:01"]


def test_save_failure_is_reported_not_swallowed(tmp_path):
    wl = make(tmp_path)
    (tmp_path / "whitelist.json.tmp").mkdir()  # blocks the temp file
    assert wl.add("wifi", "AA:BB:CC:DD:EE:03", "X")  # still active in memory
    assert wl.is_blocked("AA:BB:CC:DD:EE:03")
    assert wl.save_error
    assert wl.save() is False


def test_truncated_file_is_kept_aside_not_overwritten(tmp_path):
    path = tmp_path / "whitelist.json"
    wl = make(tmp_path)
    wl.add("wifi", "AA:BB:CC:DD:EE:01", "Home")
    wl.add("wifi", "AA:BB:CC:DD:EE:02", "Office")
    damaged = path.read_bytes()[:40]
    path.write_bytes(damaged)
    (tmp_path / "whitelist.json.bak").unlink(missing_ok=True)

    broken = make(tmp_path)
    assert broken.count == 0
    assert "EMPTY" in broken.load_error
    kept = list(tmp_path.glob("whitelist.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_bytes() == damaged

    # Adding a device afterwards must not destroy the evidence.
    assert broken.add("ble", "AA:BB:CC:DD:EE:09", "New")
    assert kept[0].read_bytes() == damaged
    assert macs(make(tmp_path)) == ["AA:BB:CC:DD:EE:09"]


def test_truncated_file_is_restored_from_backup(tmp_path):
    path = tmp_path / "whitelist.json"
    wl = make(tmp_path)
    wl.add("wifi", "AA:BB:CC:DD:EE:01", "Home")
    wl.add("wifi", "AA:BB:CC:DD:EE:02", "Office")  # .bak now holds entry 1
    wl.add("wifi", "AA:BB:CC:DD:EE:03", "Cafe")    # .bak now holds 1+2
    damaged = path.read_bytes()[:30]
    path.write_bytes(damaged)

    restored = make(tmp_path)
    assert macs(restored) == ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"]
    assert "restored" in restored.load_error
    kept = list(tmp_path.glob("whitelist.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_bytes() == damaged
    # The main file is valid again, so the next start is clean.
    again = make(tmp_path)
    assert macs(again) == macs(restored) and again.load_error == ""


def test_damaged_file_never_replaces_good_backup(tmp_path):
    path = tmp_path / "whitelist.json"
    wl = make(tmp_path)
    wl.add("wifi", "AA:BB:CC:DD:EE:01", "Home")
    wl.add("wifi", "AA:BB:CC:DD:EE:02", "Office")
    backup = (tmp_path / "whitelist.json.bak").read_bytes()
    path.write_text("not json")
    wl._refresh_backup()
    assert (tmp_path / "whitelist.json.bak").read_bytes() == backup


@pytest.mark.parametrize("payload", ['{"mac": "AA"}', '"text"', "42", "[null, 3]"])
def test_wrong_shapes_do_not_crash(tmp_path, payload):
    (tmp_path / "whitelist.json").write_text(payload)
    wl = make(tmp_path)
    assert wl.count == 0
    assert wl.load_error  # something is reported


def test_malformed_entries_are_skipped_but_good_ones_survive(tmp_path):
    (tmp_path / "whitelist.json").write_text(json.dumps([
        {"type": "wifi", "mac": "aa:bb:cc:dd:ee:01", "name": "Home"},
        {"type": "wifi", "mac": None},
        "junk",
        {"type": "ble", "mac": "aa:bb:cc:dd:ee:02", "name": 7},
    ]))
    wl = make(tmp_path)
    assert macs(wl) == ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"]
    assert "2 malformed entries" in wl.load_error
    assert wl.entries[1].name == "7"


def test_unreadable_file_is_never_overwritten(tmp_path):
    path = tmp_path / "whitelist.json"
    path.mkdir()  # exists, but open() raises an OSError
    wl = make(tmp_path)
    assert "cannot be read" in wl.load_error
    assert wl.add("wifi", "AA:BB:CC:DD:EE:01", "Home")
    assert wl.save_error
    assert path.is_dir()


def test_app_reports_a_whitelist_change_that_was_not_saved(game):
    game._whitelist = NS(save_error="No space left on device")
    game._wl_check_saved()
    text, color = game.msg.call_args.args
    assert "NOT SAVED" in text and color == appmod.C_ERROR
    assert "No space left" in game._term_add.call_args.args[0]

    game.msg.reset_mock()
    game._whitelist = NS(save_error="")
    game._wl_check_saved()
    game.msg.assert_not_called()
