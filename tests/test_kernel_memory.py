"""kernel_memory: wired memory from vm_stat, kernel zones from zprint and queued Mach messages per process
from lsmp, each read through a runner that may fail or time out. All text invented in the tools' shapes."""
import os
import signal
import sys
import time

from claude_ops import kernel_memory as km

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                     3776.
Pages active:                                 289615.
Pages wired down:                             131072.
Pages purgeable:                                  26.
"""

ZPRINT = """                            elem         cur         max        cur         max         cur  alloc  alloc                total
zone name                   size        size        size      #elts       #elts       inuse   size  count               allocs
-------------------------------------------------------------------------------------------------------------------------------
vm.permanent                   1        176K        176K     180224      180224      174450    16K  16384                 170K
ipc.kmsgs                    256      91360K      91728K     365440      366912      364936    16K     64  C      48622114278K
vm.pages.array                48      94672K      94672K    2019669     2019669     2019495    16K    341 XC            94663K
data.kalloc.1024            1024    2097152K    2097152K    2097152     2097152     2097000    16K     16  C      34790009164K
VM.map.entries                64      94512K     313264K    1512192     5012224     1311775    16K    256  C       3645497790K
NFS.mount                   1400          0K          0K          0           0           0    32K     23  C                0B
dtrace.fasttrap_probe_t[$    112        256K      20736K       2340      189586        1868    16K    146  C        196870506K
-------------------------------------------------------------------------------------------------------------
                                                               kmod          vm        peak               cur
wired memory                                                     id         tag        size  waste       size
-------------------------------------------------------------------------------------------------------------
VM_KERN_COUNT_BOOT_STOLEN                                                   266                       902528K
zones                                                                                                9269890K
total                                                                                  13794.96M of 13788.27M
data.kalloc.1024[raw]                                                                                2097000K
"""

LSMP = """Ignoring failure of mach_port_space_info() for task 1234 for '-all'
Process (0) : kernel_task
  name      ipc-object    rights     flags   boost  reqs  recv  send sonce oref  qlimit  msgcount  context            identifier  type
---------   ----------  ----------  -------- -----  ---- ----- ----- ----- ----  ------  --------  ------------------ ----------- ------------
0x00000103  0x291f3850  send        --------        ---            1                                                  0x00000000  (-) Unknown Process
Process (501) : example-watcher
  name      ipc-object    rights     flags   boost  reqs  recv  send sonce oref  qlimit  msgcount  context            identifier  type
0x00000103  0x9327afcf  send        --------        ---            4                                                  0x00000000  THREAD-CONTROL (0xe08aad9)
0x0000030b  0xbb0051db  recv        --------     0  ---      1               N        5         0  0x0000000000000000
0x00002223  0x88efe404  recv,send   --------     0  ---      1     1         Y     1024      1024  0x0000000000000000
0x0000275b  0x17751283  recv,send   --------     0  ---      1     1         Y     1024       300  0x0000000000000000
Process (502) : example-daemon
0x00000c03  0xd26bacf1  recv        ---G----     0  -N-      1           1   Y        5         2  0x0000000af8de37a0
 -          0xf9de385c  recv,send   ---G----     0  DN-      1     1     1   Y        5         4  0x0000000af8c6c900 0x0000401b  (437) other
Process (503) : quiet-app
0x00000c03  0xd26bacf2  recv        --------     0  ---      1               N        5         0  0x0000000000000000
"""


def fake(outputs):
    """A runner that answers each command by its program's name, and records what it was asked."""
    asked = []

    def run(cmd, timeout, env):
        asked.append((list(cmd), timeout, env))
        for name, out in outputs.items():
            if any(part.endswith("/" + name) for part in cmd):
                return out
        return None
    return run, asked


def test_wired_from_vm_stat():
    assert km.parse_vm_stat(VM_STAT) == 131072 * 16384 / km.GB == 2.0
    assert km.parse_vm_stat("") is None
    assert km.parse_vm_stat("Pages wired down: 5.") is None   # no page size, no guess


def test_zones_largest_first_and_only_the_zone_table():
    zones = km.parse_zprint(ZPRINT)
    assert [z.name for z in zones][:3] == ["data.kalloc.1024", "vm.pages.array", "VM.map.entries"]
    top = zones[0]
    assert top.size == top.peak == 2097152 * 1024 and top.elements == 2097152 and top.at_peak
    entries = next(z for z in zones if z.name == "VM.map.entries")
    assert entries.size == 94512 * 1024 and entries.peak == 313264 * 1024 and not entries.at_peak
    names = {z.name for z in zones}
    # a row with flags, one without, a truncated name and an empty zone all read
    assert {"ipc.kmsgs", "vm.permanent", "dtrace.fasttrap_probe_t[$", "NFS.mount"} <= names
    # the wired-memory table's rows are not zones
    assert not names & {"zones", "total", "VM_KERN_COUNT_BOOT_STOLEN", "data.kalloc.1024[raw]"}
    assert km.parse_zprint("") == []


def test_queued_per_process_counts_each_port_once():
    holders = km.parse_lsmp(LSMP)
    assert [(h.pid, h.name, h.queued, h.ports, h.full) for h in holders] == [
        (501, "example-watcher", 1324, 2, 1),
        (502, "example-daemon", 2, 1, 0),      # the "-" row is a port set's member, counted on its own row
    ]
    assert km.parse_lsmp("") == []


VM_STAT_COMPRESSOR = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                    12345.
Pages wired down:                             131072.
Pages stored in compressor:                  2440385.
Pages occupied by compressor:                 562247.
Decompressions:                            512226489.
Compressions:                              545126436.
"""

SYSCTL_COMPRESSOR = """vm.compressor.pages_compressed_limit: 13060760
vm.compressor.segment.total: 296167
vm.compressor.segment.limit: 1632595
"""


def test_compressor_is_a_share_of_the_kernels_own_limit_not_of_memory():
    c = km.parse_compressor(VM_STAT_COMPRESSOR, SYSCTL_COMPRESSOR)
    assert c.pages == 2440385 and c.pages_limit == 13060760
    assert c.segments == 296167 and c.segments_limit == 1632595
    assert c.compressions == 545126436 and c.decompressions == 512226489
    assert round(c.pages_pct, 1) == 18.7
    assert round(c.segments_pct, 1) == 18.1
    assert c.at_limit is False


def test_either_count_reaching_its_own_limit_is_at_limit():
    full_pages = km.Compressor(pages=100, pages_limit=100, segments=1, segments_limit=100,
                               compressions=0, decompressions=0)
    full_segs = km.Compressor(pages=1, pages_limit=100, segments=100, segments_limit=100,
                              compressions=0, decompressions=0)
    # ⭐ a near miss on each side: one short of the limit is NOT at it, so the check is not simply
    # answering true for anything large
    nearly = km.Compressor(pages=99, pages_limit=100, segments=99, segments_limit=100,
                           compressions=0, decompressions=0)
    assert full_pages.at_limit and full_segs.at_limit
    assert not nearly.at_limit


def test_a_missing_figure_answers_none_rather_than_a_zero_that_reads_as_empty():
    # each text in turn loses one line it must carry
    for drop in ("Pages stored in compressor", "Compressions:", "Decompressions:"):
        text = "\n".join(l for l in VM_STAT_COMPRESSOR.splitlines() if drop not in l)
        assert km.parse_compressor(text, SYSCTL_COMPRESSOR) is None, drop
    for drop in ("pages_compressed_limit", "segment.total", "segment.limit"):
        text = "\n".join(l for l in SYSCTL_COMPRESSOR.splitlines() if drop not in l)
        assert km.parse_compressor(VM_STAT_COMPRESSOR, text) is None, drop
    # ⭐ the must-match control: with both texts whole it DOES read, so the None above is the missing
    # line and not the parser failing on this text in general
    assert km.parse_compressor(VM_STAT_COMPRESSOR, SYSCTL_COMPRESSOR) is not None


def test_the_two_counters_are_not_read_from_each_others_lines():
    # ⛔ These two are the easiest pair in this text to swap, because one name contains the other
    # and the numbers are the same length. The capital letter is what separates them, since
    # "Decompressions" carries a lowercase c, so a pattern that ever became case-insensitive would
    # read the first line for both. This check fixes which number belongs to which name, which is
    # what a reader of a rate would otherwise have to take on trust.
    c = km.parse_compressor(VM_STAT_COMPRESSOR, SYSCTL_COMPRESSOR)
    assert c.compressions == 545126436
    assert c.decompressions == 512226489


def test_the_compressor_reader_needs_no_root_and_passes_the_callers_env():
    seen = []

    def run(cmd, timeout, env):
        seen.append((list(cmd), timeout, env))
        return VM_STAT_COMPRESSOR if cmd[0].endswith("vm_stat") else SYSCTL_COMPRESSOR

    env = {"PATH": "/usr/bin:/bin"}
    c = km.read_compressor(run=run, env=env, timeout=5)
    assert round(c.pages_pct, 1) == 18.7
    assert [cmd[0] for cmd, _, _ in seen] == ["/usr/bin/vm_stat", "/usr/sbin/sysctl"]
    assert not any("sudo" in part for cmd, _, _ in seen for part in cmd)
    assert all(t == 5 and e is env for _, t, e in seen)


def test_the_compressor_reader_answers_none_when_either_tool_cannot_run():
    assert km.read_compressor(run=lambda c, t, e: None) is None
    only_vm = lambda c, t, e: VM_STAT_COMPRESSOR if c[0].endswith("vm_stat") else None
    only_ctl = lambda c, t, e: None if c[0].endswith("vm_stat") else SYSCTL_COMPRESSOR
    assert km.read_compressor(run=only_vm) is None
    assert km.read_compressor(run=only_ctl) is None


def test_readers_use_sudo_n_a_timeout_and_the_callers_env():
    run, asked = fake({"vm_stat": VM_STAT, "zprint": ZPRINT, "lsmp": LSMP})
    env = {"PATH": "/usr/bin:/bin"}
    assert km.wired_gb(run=run, env=env) == 2.0
    assert km.read_zones(run=run, env=env, timeout=7)[0].name == "data.kalloc.1024"
    assert km.read_queued(run=run, env=env)[0].pid == 501
    assert asked[0] == (["/usr/bin/vm_stat"], km.TIMEOUT_S, env)
    assert asked[1] == (["/usr/bin/sudo", "-n", "/usr/bin/zprint", "-t"], 7, env)
    assert asked[2][0] == ["/usr/bin/sudo", "-n", "/usr/bin/lsmp", "-a"]


def test_a_tool_that_cannot_run_is_unknown_never_empty():
    run, _ = fake({})
    assert km.wired_gb(run=run) is None
    assert km.read_zones(run=run) is None
    assert km.read_queued(run=run) is None
    # it ran and printed something that is not its table: still unknown
    run, _ = fake({"zprint": "sudo: a password is required\n", "lsmp": "usage: lsmp\n"})
    assert km.read_zones(run=run) is None and km.read_queued(run=run) is None
    # it ran and found no message waiting anywhere: an empty list, which is an answer
    run, _ = fake({"lsmp": "Process (503) : quiet-app\n0x00000c03  0xd26bacf2  recv        --------     0  ---"
                           "      1               N        5         0  0x0000000000000000 \n"})
    assert km.read_queued(run=run) == []


def test_the_default_runner_gives_none_on_failure_and_on_timeout():
    assert km._run([sys.executable, "-c", "print('ok')"], 10, None) == "ok\n"
    assert km._run([sys.executable, "-c", "import sys; sys.exit(3)"], 10, None) is None
    assert km._run(["/nonexistent/tool"], 10, None) is None
    assert km._run([sys.executable, "-c", "import time; time.sleep(5)"], 0.2, None) is None
    # the environment passed is the one the command gets
    out = km._run([sys.executable, "-c", "import os; print(os.environ.get('KM_PROBE'))"], 10,
                  {"KM_PROBE": "seen", "PATH": "/usr/bin:/bin"})
    assert out == "seen\n"


def test_a_command_past_its_timeout_gets_sigterm_first(tmp_path):
    # sudo passes SIGTERM on to the program it runs and cannot pass on SIGKILL, so TERM must come first
    mark = tmp_path / "termed"
    script = ("import pathlib, signal, sys, time\n"
              "def bye(*_):\n"
              f"    pathlib.Path({str(mark)!r}).write_text('term')\n"
              "    sys.exit(0)\n"
              "signal.signal(signal.SIGTERM, bye)\n"
              "time.sleep(30)\n")
    began = time.monotonic()
    assert km._run([sys.executable, "-c", script], 2, None) is None
    assert mark.read_text() == "term"
    assert time.monotonic() - began < 15


def test_a_command_that_ignores_sigterm_is_killed(monkeypatch):
    monkeypatch.setattr(km, "TERM_GRACE_S", 0.3)
    script = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)\n"
    began = time.monotonic()
    assert km._run([sys.executable, "-c", script], 1, None) is None
    assert time.monotonic() - began < 15


def test_a_child_that_outlives_the_command_does_not_hold_the_reader(monkeypatch, tmp_path):
    # the command ends at SIGTERM, its child ignores SIGTERM and keeps the output pipe open, as a root tool
    # that ignored the SIGTERM sudo passed on would after sudo itself is killed
    monkeypatch.setattr(km, "TERM_GRACE_S", 0.3)
    pidfile = tmp_path / "child.pid"
    child = ("import os, pathlib, signal, time\n"
             "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
             f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()))\n"
             "time.sleep(60)\n")
    parent = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {child!r}])\ntime.sleep(60)\n"
    began = time.monotonic()
    try:
        assert km._run([sys.executable, "-c", parent], 2, None) is None
        assert time.monotonic() - began < 15
    finally:
        if pidfile.exists():
            os.kill(int(pidfile.read_text()), signal.SIGKILL)
