"""Network scan result parsing and management."""

import re
from typing import Optional

from .app_state import AppState, Network


class NetworkManager:
    """Parse ESP32 scan output and manage the network list in AppState."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    # The firmware prints ``"%d","%s","%s","<MAC>","%d","%s","%d","%s"`` where
    # the SSID and vendor have *already* passed through ``escape_csv_field``
    # (wrapped in a second pair of quotes, with embedded quotes doubled, when
    # they contain ``,`` ``"`` CR or LF).  That is not RFC 4180, so a CSV
    # parser mangles it, and splitting on ``","`` lets an SSID such as
    # ``","","11:22:33:44:55:66","1`` forge the BSSID and channel columns.
    # Everything after the SSID/vendor is firmware-controlled and the BSSID
    # has a fixed shape, so anchor the parse on the right and treat whatever
    # lies between the index and the BSSID as the SSID and vendor.
    _NETWORK_RE = re.compile(
        r'^"(?P<index>[^",]*)","(?P<head>.*)","'
        r'(?P<bssid>[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})"'
        r',"(?P<channel>[^",]*)","(?P<auth>[^",]*)"'
        r',"(?P<rssi>[^",]*)","(?P<band>[^",]*)"'
        r'(?:,"[^"]*")*$')

    @staticmethod
    def _unescape_field(raw: str) -> Optional[str]:
        """Undo ``escape_csv_field``; ``None`` if ``raw`` is not its output."""
        if raw.startswith('"'):
            if len(raw) < 2 or not raw.endswith('"'):
                return None
            inner = raw[1:-1]
            if '"' in inner.replace('""', ""):
                return None
            return inner.replace('""', '"')
        if any(ch in raw for ch in '",\r\n'):
            return None  # special characters are always quoted by the firmware
        return raw

    @classmethod
    def _split_ssid_vendor(cls, head: str) -> Optional[tuple[str, str]]:
        """Split ``<ssid>","<vendor>`` at the rightmost valid separator.

        The vendor comes from a firmware table, so the separator that
        belongs to the line is the last one; any ``","`` further left was
        injected through the (attacker-controlled) SSID.
        """
        cuts: list[int] = []
        pos = head.rfind('","')
        while pos != -1:
            cuts.append(pos)
            pos = head.rfind('","', 0, pos + 2)  # include overlapping hits
        if not cuts:
            return None
        for cut in cuts:
            ssid = cls._unescape_field(head[:cut])
            vendor = cls._unescape_field(head[cut + 3:])
            if ssid is not None and vendor is not None:
                return ssid, vendor
        # Not firmware-escaped (older builds): best effort at the last cut.
        cut = cuts[0]
        return head[:cut].strip('"'), head[cut + 3:].strip('"')

    def parse_network_line(self, line: str) -> Optional[Network]:
        """Parse a CSV network line from ESP32 output.

        Expected format:
        "index","ssid","vendor","bssid","channel","auth","rssi","band"
        """
        if not line.startswith('"'):
            return None
        match = self._NETWORK_RE.match(line.rstrip("\r\n"))
        if match is None:
            return None
        split = self._split_ssid_vendor(match.group("head"))
        if split is None:
            return None
        ssid, vendor = split
        return Network(
            index=match.group("index"),
            ssid=ssid if ssid else "<hidden>",
            vendor=vendor,
            bssid=match.group("bssid"),
            channel=match.group("channel"),
            auth=match.group("auth"),
            rssi=match.group("rssi"),
            band=match.group("band"),
        )

    def add_network(self, line: str) -> bool:
        """Parse line and append to state.networks. Returns True if added."""
        net = self.parse_network_line(line)
        if net:
            self.state.networks.append(net)
            return True
        return False

    def clear(self) -> None:
        self.state.networks.clear()
        self.state.scan_done = False

    @staticmethod
    def rssi_level(rssi_str: str) -> str:
        """Return 'good', 'fair', or 'weak' for palette mapping."""
        try:
            val = int(rssi_str.replace("dBm", "").strip())
        except (ValueError, AttributeError):
            return "weak"
        if val >= -50:
            return "good"
        if val >= -70:
            return "fair"
        return "weak"

    # ------------------------------------------------------------------
    # Sniffer result parsing
    # ------------------------------------------------------------------

    _ap_re = re.compile(r"^(.+),\s*CH(\d+):\s*(\d+)")
    _mac_re = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")
    _probe_re = re.compile(r"^(.+?)\s*\(([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\)")
    _pkt_count_re = re.compile(r"count[:\s]+(\d+)", re.IGNORECASE)

    def parse_sniffer_results(self, lines: list[str]) -> None:
        """Parse ``show_sniffer_results`` output into state.sniffer_aps."""
        from .app_state import SnifferAP

        self.state.sniffer_aps.clear()
        current_ap: Optional[SnifferAP] = None

        for line in lines:
            m = self._ap_re.match(line)
            if m:
                current_ap = SnifferAP(
                    ssid=m.group(1).strip(),
                    channel=int(m.group(2)),
                    client_count=int(m.group(3)),
                )
                self.state.sniffer_aps.append(current_ap)
                continue

            if current_ap and self._mac_re.match(line):
                current_ap.clients.append(line.strip())

    def parse_probes(self, lines: list[str]) -> None:
        """Parse ``show_probes`` output into state.sniffer_probes."""
        from .app_state import ProbeEntry

        self.state.sniffer_probes.clear()
        for line in lines:
            m = self._probe_re.match(line)
            if m:
                self.state.sniffer_probes.append(
                    ProbeEntry(ssid=m.group(1).strip(), mac=m.group(2))
                )

    def extract_packet_count(self, line: str) -> Optional[int]:
        """Try to extract a cumulative sniffer packet count from *line*."""
        patterns = [
            r"(\d+)\s+packets?",
            r"captured[:\s]+(\d+)",
            r"total[:\s]+(\d+)",
            r"pkts[:\s]+(\d+)",
            r"count[:\s]+(\d+)",
            r"packets captured[:\s]+(\d+)",
            r"\bpkt\s*#?\s*(\d+)",
        ]
        for pat in patterns:
            m = re.search(pat, line, re.IGNORECASE)
            if m:
                return int(m.group(1))
        return None
