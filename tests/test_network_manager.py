"""Scan-line parsing, including hostile SSIDs, against the real wire format."""

import random

import pytest

from watchdogs.app_state import AppState
from watchdogs.network_manager import NetworkManager


def fw_escape(text, output_size=64):
    """Port of projectZero ``escape_csv_field`` (ASCII input)."""
    needs = any(ch in text for ch in ',"\r\n')
    out = []
    if needs and len(out) < output_size - 1:
        out.append('"')
    for ch in text:
        if len(out) >= output_size - 2:
            break
        if ch == '"':
            if len(out) < output_size - 3:
                out += ['"', '"']
        else:
            out.append(ch)
    if needs and len(out) < output_size - 1:
        out.append('"')
    return "".join(out)


def fw_line(ssid, vendor="", bssid="AA:BB:CC:DD:EE:FF", channel=6,
            auth="WPA2", rssi=-42, band="2.4GHz", index=1):
    """Port of ``print_network_csv``'s output (escape, then literal quotes)."""
    return (f'"{index}","{fw_escape(ssid)}","{fw_escape(vendor)}","{bssid}",'
            f'"{channel}","{auth}","{rssi}","{band}"')


@pytest.fixture
def nm():
    return NetworkManager(AppState())


def fields(net):
    return (net.index, net.ssid, net.vendor, net.bssid, net.channel,
            net.auth, net.rssi, net.band)


def test_plain_line_parses(nm):
    net = nm.parse_network_line(
        '"1","Home","Vendor","02:00:00:00:00:01","6","WPA2","-42","2.4GHz"')
    assert fields(net) == ("1", "Home", "Vendor", "02:00:00:00:00:01",
                           "6", "WPA2", "-42", "2.4GHz")


def test_empty_ssid_is_hidden_and_crlf_and_extra_columns_are_tolerated(nm):
    net = nm.parse_network_line(fw_line("") + "\r\n")
    assert net.ssid == "<hidden>"
    net = nm.parse_network_line(fw_line("Home") + ',"future"')
    assert (net.ssid, net.bssid) == ("Home", "AA:BB:CC:DD:EE:FF")


HOSTILE = [
    "Home", "a,b", 'a"b', '"', '""', ",", '","', '","","11:22:33:44:55:66","1',
    'x","AA:BB:CC:DD:EE:11","99","WPA3","-1","5GHz',
    '"","AA:BB:CC:DD:EE:11"",""1"',
    'a"', '"a', ' , ', "Cafe \"Free\" WiFi",
]
VENDORS = ["", "Intel", "Apple, Inc.", 'Odd "Name" Co']


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("ssid", HOSTILE)
def test_ssid_cannot_forge_other_columns(nm, ssid, vendor):
    line = fw_line(ssid, vendor, channel=11, auth="WPA2/WPA3 Mixed",
                   rssi=-71, band="5GHz", index=7)
    net = nm.parse_network_line(line)
    assert net is not None
    assert fields(net) == ("7", ssid if ssid else "<hidden>", vendor,
                           "AA:BB:CC:DD:EE:FF", "11", "WPA2/WPA3 Mixed",
                           "-71", "5GHz")


def test_random_hostile_ssids_never_move_the_trusted_columns(nm):
    rng = random.Random(0xC5)
    alphabet = ['"', ",", '","', "AA:BB:CC:DD:EE:99", "1", "x", " ", '""']
    for _ in range(3000):
        # Real SSIDs are at most 32 bytes; stay clear of the firmware's
        # 64-byte escape buffer so the round trip is exact.
        ssid = "".join(
            rng.choice(alphabet) for _ in range(rng.randint(0, 6)))[:16]
        vendor = rng.choice(VENDORS)
        net = nm.parse_network_line(fw_line(ssid, vendor, channel=3, rssi=-60))
        assert net is not None, ssid
        assert (net.bssid, net.channel, net.auth, net.rssi, net.band) == (
            "AA:BB:CC:DD:EE:FF", "3", "WPA2", "-60", "2.4GHz"), ssid
        assert net.ssid == (ssid or "<hidden>"), ssid
        assert net.vendor == vendor, ssid


def test_truncated_long_quote_ssid_still_parses_trusted_columns(nm):
    net = nm.parse_network_line(fw_line('"' * 32, "Intel"))
    assert net is not None and net.bssid == "AA:BB:CC:DD:EE:FF"
    assert net.vendor == "Intel" and set(net.ssid) == {'"'}


@pytest.mark.parametrize("line", [
    "",
    "not csv at all",
    '"1","Home","Vendor"',
    '"1","Home","Vendor","not-a-mac","6","WPA2","-42","2.4GHz"',
    '"1","Home","Vendor","AA:BB:CC:DD:EE:FF","6","WPA2","-42"',
    '"1","AA:BB:CC:DD:EE:FF","6","WPA2","-42","2.4GHz"',
    '"1","Home","AA:BB:CC:DD:EE:FF","6","WPA2","-42","2.4GHz"',
])
def test_malformed_lines_are_rejected(nm, line):
    assert nm.parse_network_line(line) is None


def test_add_network_appends_only_valid_lines(nm):
    assert nm.add_network(fw_line("Home"))
    assert not nm.add_network('"1","broken"')
    assert [n.ssid for n in nm.state.networks] == ["Home"]
