#!/usr/bin/env python3
"""
ipv6-stats.py -- report the percentage of interface traffic that has been
IPv6 since the machine's last boot.

Data sources (both are LIVE KERNEL COUNTERS):
  - /proc/net/dev             total rx+tx bytes per interface
  - /proc/net/dev_snmp6/<if>  IPv6-only rx+tx byte counters

Both reset to zero on reboot. The reported "since boot" window assumes
the interface and its IPv6 counters have remained intact since then;
recreating either can start a new counter period. If you need a longer
window, these counters have to be polled and persisted over time yourself.

Precision caveat: the two sources count slightly different things.
/proc/net/dev reports frame bytes as seen by the interface, which on
typical Ethernet NICs includes the L2/MAC header, while Ip6InOctets/
Ip6OutOctets count L3 (IP datagram) bytes only. The IPv6 share is
therefore slightly under-reported (~1% for full-size frames at MTU
1500), and the "non-IPv6" remainder also includes L2 overhead and
non-IP protocols such as ARP.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PROC_NET_DEV = Path("/proc/net/dev")
PROC_NET_ROUTE = Path("/proc/net/route")
PROC_NET_DEV_SNMP6 = Path("/proc/net/dev_snmp6")
PROC_STAT = Path("/proc/stat")

RTF_UP = 0x0001
RTF_REJECT = 0x0200


@dataclass
class TrafficShare:
    interface: str
    total_bytes: int
    ipv6_bytes: int
    since: datetime

    def __post_init__(self) -> None:
        # A reset between reads can make the counters incomparable. Report
        # the bad sample so the index builder keeps its last complete page.
        if not 0 <= self.ipv6_bytes <= self.total_bytes:
            raise ValueError(
                f"inconsistent traffic counters for {self.interface!r}: "
                f"IPv6={self.ipv6_bytes}, total={self.total_bytes}; "
                "counters may have reset between reads"
            )

    @property
    def non_ipv6_bytes(self) -> int:
        return self.total_bytes - self.ipv6_bytes

    @property
    def ipv6_pct(self) -> float:
        if self.total_bytes == 0:
            return 0.0
        return (self.ipv6_bytes / self.total_bytes) * 100


def default_interface() -> str:
    """Return the first up, non-reject IPv4 /0 route's interface."""
    for line in PROC_NET_ROUTE.read_text().splitlines()[1:]:
        fields = line.split()
        # A zero destination alone also matches routes such as 0.0.0.0/1.
        # Require a zero mask and usable flags before choosing an interface.
        if (len(fields) < 8 or fields[1] != "00000000"
                or fields[7] != "00000000"):
            continue
        try:
            flags = int(fields[3], 16)
        except ValueError:
            continue
        if flags & RTF_UP and not flags & RTF_REJECT:
            return fields[0]
    raise RuntimeError("no usable IPv4 default route found in /proc/net/route")


def total_bytes_for(interface: str) -> int:
    """rx_bytes + tx_bytes for `interface` from /proc/net/dev."""
    for line in PROC_NET_DEV.read_text().splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if name.strip() != interface:
            continue
        fields = rest.split()
        # rx_bytes is field 0 and tx_bytes field 8. A short row used to raise
        # IndexError, which escaped main()'s handler as a traceback.
        if len(fields) < 9:
            raise RuntimeError(
                f"malformed /proc/net/dev row for {interface!r}: "
                f"{len(fields)} fields, expected at least 9"
            )
        rx_bytes = int(fields[0])
        tx_bytes = int(fields[8])
        return rx_bytes + tx_bytes
    raise RuntimeError(f"interface {interface!r} not found in /proc/net/dev")


def ipv6_bytes_for(interface: str) -> int:
    """Ip6InOctets + Ip6OutOctets for `interface` from dev_snmp6."""
    path = PROC_NET_DEV_SNMP6 / interface
    if not path.exists():
        raise RuntimeError(
            f"{path} does not exist -- per-interface IPv6 SNMP stats need "
            "CONFIG_IPV6 in the kernel and interface MTU >= 1280 (no IPv6 "
            "address required). Check kernel IPv6 support, this interface's "
            "MTU, and whether IPv6 is disabled here via disable_ipv6."
        )
    counters: dict[str, int] = {}
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) == 2:
            counters[fields[0]] = int(fields[1])
    try:
        return counters["Ip6InOctets"] + counters["Ip6OutOctets"]
    except KeyError as exc:
        raise RuntimeError(f"missing counter {exc} in {path}") from exc


def boot_time() -> datetime:
    for line in PROC_STAT.read_text().splitlines():
        if line.startswith("btime "):
            return datetime.fromtimestamp(int(line.split()[1]))
    raise RuntimeError("btime not found in /proc/stat")


def gather(interface: str) -> TrafficShare:
    # Sample the IPv6 subset first. Reading the total first lets traffic
    # arriving between reads inflate the numerator past an older denominator,
    # particularly soon after boot when the accumulated counters are small.
    ipv6_bytes = ipv6_bytes_for(interface)
    total_bytes = total_bytes_for(interface)
    return TrafficShare(
        interface=interface,
        total_bytes=total_bytes,
        ipv6_bytes=ipv6_bytes,
        since=boot_time(),
    )


def format_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PiB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-i", "--interface",
        help="interface to report on (default: first usable IPv4 default route)",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="also print raw byte counts",
    )
    args = parser.parse_args(argv)

    try:
        interface = args.interface or default_interface()
        share = gather(interface)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    since_str = share.since.strftime("%Y-%m-%d %H:%M")
    print(
        f"       {share.ipv6_pct:.1f}% of traffic on "
        f"{interface} has been IPv6 since {since_str}"
    )

    if args.verbose:
        print(f"  non-IPv6: {format_bytes(share.non_ipv6_bytes)}")
        print(f"  ipv6:     {format_bytes(share.ipv6_bytes)}")
        print(f"  total:    {format_bytes(share.total_bytes)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
