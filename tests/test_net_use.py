"""net_use: reading nettop's and netstat's text, and telling the internet from the home network."""
from __future__ import annotations

import pytest

from claude_ops import net_use

# the far addresses on the internet are public resolvers, because the documentation ranges count as local
NETTOP = """time,,bytes_in,
10:00:00.000000,fetch.100,999999,
10:00:00.000000,tcp4 192.0.2.5:5000<->1.1.1.1:443,999999,
time,,bytes_in,
10:00:03.000000,fetch.100,700,
10:00:03.000000,tcp4 192.0.2.5:5000<->1.1.1.1:443,600,
10:00:03.000000,tcp4 192.0.2.5:5001<->192.168.1.9:8883,100,
10:00:03.000000,fetch.101,50,
10:00:03.000000,tcp4 192.0.2.5:5002<->1.1.1.1:443,50,
10:00:03.000000,Two Words.200,40,
10:00:03.000000,tcp6 fe80::1%en0.5003<->2606:4700:4700::1111.443,30,
10:00:03.000000,udp4 *:5353<->*:*,10,
10:00:03.000000,idle.300,0,
"""

NETSTAT = """Name       Mtu   Network       Address            Ipkts Ierrs     Ibytes    Opkts Oerrs     Obytes  Coll
en0        1500  <Link#15>   00:00:5e:00:53:01 100     0       5000       90     0       4000     0
en0        1500  host        fe80:f::1              100     -       5000       90     -       4000     -
"""


def test_only_the_second_sample_counts():
    programs = net_use.parse(NETTOP)
    assert [(p.name, p.pid, p.received) for p in programs] == [
        ("fetch", 100, 700), ("fetch", 101, 50), ("Two Words", 200, 40), ("idle", 300, 0)]


def test_one_sample_is_not_a_reading():
    with pytest.raises(net_use.CouldNotRead):
        net_use.parse(NETTOP.split("time,,bytes_in,\n10:00:03", 1)[0])


def test_far_addresses():
    assert net_use.far_address("tcp4 192.0.2.5:1<->1.1.1.1:443") == "1.1.1.1"
    assert net_use.far_address("tcp6 fe80::1%en0.1<->2606:4700:4700::1111.443") == "2606:4700:4700::1111"
    assert net_use.far_address("udp4 *:5353<->*:*") is None
    assert net_use.far_address("udp6 *.5353<->*.*") is None


@pytest.mark.parametrize("address, expected", [
    ("1.1.1.1", "internet"), ("192.168.1.9", "local"), ("10.0.0.1", "local"), ("100.64.0.1", "local"),
    ("fe80::1", "local"), ("224.0.0.251", "local"), (None, "unknown"), ("name.example.org", "unknown")])
def test_kind(address, expected):
    assert net_use.kind(address) == expected


def test_summary_leaves_the_home_network_out_and_counts_copies():
    out = net_use.summary(net_use.parse(NETTOP))
    assert out["bytes"] == {"internet": 680, "local": 100, "unknown": 10}
    assert [(e["name"], e["received"], e["unknown"], e["pids"]) for e in out["programs"]] == [
        ("fetch", 650, 0, [100, 101]), ("Two Words", 30, 10, [200])]
    assert out["most_shared"] == {"address": "1.1.1.1", "processes": 2}


def test_nothing_from_the_internet():
    out = net_use.summary([])
    assert out["programs"] == [] and out["most_shared"] is None


def test_counter():
    assert net_use.parse_counter(NETSTAT) == 5000
    with pytest.raises(net_use.CouldNotRead):
        net_use.parse_counter("Name Mtu\n")


def test_ancestor():
    parents = {30: 20, 20: 10, 10: 1, 1: 0}
    assert net_use.ancestor_in(30, parents, {10}) == 10
    assert net_use.ancestor_in(30, parents, {30}) == 30
    assert net_use.ancestor_in(30, parents, {99}) is None
    assert net_use.ancestor_in(5, {5: 6, 6: 5}, {99}) is None


def test_bytes_of_ended_connections_are_not_lost():
    ended = net_use.Program("fetch", 1, 1000, (net_use.Connection("1.1.1.1", 100),))
    gone = net_use.Program("once", 2, 500, ())
    out = net_use.summary([ended, gone])
    assert out["bytes"] == {"internet": 100, "local": 0, "unknown": 1400}
    assert [(e["name"], e["received"], e["unknown"], e["pids"]) for e in out["programs"]] == [
        ("fetch", 100, 900, [1]), ("once", 0, 500, [2])]
