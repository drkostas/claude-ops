"""The network watchdog of the rover: what it does to the link, and when it leaves it alone. Nothing here touches a network."""
import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "src/claude_ops/rover/netwatchdog.sh"
CUTS = ("setairportpower", "ifconfig", "airportd")


class Dog:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.state = tmp / "state"
        self.internet, self.router, self.address, self.sleep = True, True, "192.0.2.10", 0

    def run(self, **env) -> str:
        """One run with stand-in tools, its recovery steps printed and never done."""
        def tool(name: str, body: str) -> str:
            f = self.tmp / name
            f.write_text("#!/bin/bash\n" + body + "\n")
            f.chmod(0o755)
            return str(f)
        up = lambda b: "exit 0" if b else "exit 1"
        e = {"PATH": "/usr/bin:/bin", "SIMULATE": "1", "CONF": "/dev/null", "STATE_DIR": str(self.tmp), "LOGFILE": str(self.tmp / "log"),
             "PING": tool("ping", f'case "${{@: -1}}" in 192.0.2.1) {up(self.router)};; *) sleep {self.sleep}; {up(self.internet)};; esac'),
             "CURL": tool("curl", "echo Success" if self.internet else "exit 1"),
             "ROUTE": tool("route", "echo '    gateway: 192.0.2.1'"),
             "IPCONFIG": tool("ipconfig", f"echo {self.address}" if self.address else "exit 1"), **env}
        return subprocess.run(["/bin/bash", str(SCRIPT)], env=e, capture_output=True, text=True, timeout=30).stdout


@pytest.fixture
def dog(tmp_path):
    return Dog(tmp_path)


def ago(s: int) -> int:
    return int(time.time()) - s


def test_a_network_that_answers_is_left_alone(dog):
    dog.state.write_text(f"{ago(4000)} 0\n")
    assert dog.run() == ""
    last_ok, fails, *_ = dog.state.read_text().split()
    assert int(last_ok) > ago(20) and fails == "0"


def test_the_link_is_never_cut_while_the_router_answers(dog):
    """An hour without internet, and the router is there, so cutting the link repairs nothing."""
    dog.internet = False
    dog.state.write_text(f"{ago(4000)} 9 {ago(3900)}\n")
    said = dog.run()
    assert "the link is not cut" in said and "flushcache" in said
    assert not any(c in said for c in CUTS)


def test_one_lost_answer_after_an_hour_without_internet_starts_at_the_gentle_step(dog):
    """The router answered, so the link's outage is over. Its next silent look is the first of a new one."""
    dog.internet = False
    dog.state.write_text(f"{ago(4000)} 1 {ago(3900)}\n")
    assert "the link is not cut" in dog.run()
    dog.router = False
    said = dog.run()
    assert "downtime=0s" in said and "TIER1" in said


def test_dns_and_dhcp_are_not_renewed_at_each_look(dog):
    dog.internet = False
    assert "ipconfig set" in dog.run()
    assert "ipconfig set" not in dog.run() + dog.run()
    last_ok, fails, first, slow, renewed = dog.state.read_text().split()
    dog.state.write_text(f"{last_ok} {fails} {first} {slow} {ago(700)}\n")
    assert "ipconfig set" in dog.run()


@pytest.mark.parametrize("router", [True, False])
def test_a_look_that_was_too_slow_changes_nothing(dog, router):
    """On a busy machine the look itself runs late, and the router's own answer can be late as well."""
    dog.internet, dog.router, dog.sleep = False, router, 1
    dog.state.write_text(f"{ago(4000)} 1 {ago(3900)}\n")
    said = dog.run(SLOW_LOOK="2")
    assert "NO READING" in said and "SIM>" not in said


def test_after_three_slow_looks_a_real_outage_is_repaired(dog):
    dog.internet, dog.router, dog.sleep = False, False, 1
    dog.state.write_text(f"{ago(4000)} 0 0 2\n")
    assert "NO READING" in dog.run(SLOW_LOOK="2")
    assert "TIER1" in dog.run(SLOW_LOOK="2")


def test_the_first_failed_look_takes_the_gentle_step_however_old_the_last_good_one_is(dog):
    dog.internet = dog.router = False
    dog.state.write_text(f"{ago(4000)} 0\n")
    said = dog.run()
    assert "TIER1" in said and not any(c in said for c in CUTS)


@pytest.mark.parametrize("seconds, tier", [(100, "TIER2"), (300, "TIER3"), (500, "TIER4"), (800, "TIER5"), (1000, "TIER6")])
def test_a_real_outage_climbs_by_the_time_since_the_first_failed_look(dog, seconds, tier):
    dog.internet = dog.router = False
    dog.state.write_text(f"{ago(seconds + 60)} 3 {ago(seconds)}\n")
    assert tier in dog.run()


def test_a_lost_address_is_an_outage_even_when_a_router_is_named(dog):
    dog.internet, dog.address = False, ""
    dog.state.write_text(f"{ago(200)} 2 {ago(100)}\n")
    assert "TIER2" in dog.run()


def test_an_outage_that_ended_is_not_counted_into_the_next(dog):
    dog.state.write_text(f"{ago(500)} 4 {ago(450)}\n")
    assert "RECOVERED" in dog.run()
    dog.internet = dog.router = False
    assert "TIER1" in dog.run()


def test_a_line_is_written_once(dog):
    """The daemon's own output goes to a file too, and a printed copy put each line in the log twice."""
    dog.internet = dog.router = False
    # every limit at 0 is the last rung, which only writes a line while the reboot is off
    assert dog.run(SIMULATE="0", REBOOT_ENABLED="0", T1="0", T2="0", T3="0", T4="0", T5="0") == ""
    assert (dog.tmp / "log").read_text().count("DOWN fails=1") == 1


def test_a_trial_with_a_forced_fault_shows_the_step_of_its_time(dog):
    dog.state.write_text(f"{ago(600)} 3 {ago(500)}\n")
    said = dog.run(FORCE_DOWN="1")
    assert "TIER4" in said and "SIM> ifconfig" in said
