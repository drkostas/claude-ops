"""The held-devices hook: a command that takes over a device somebody holds is refused, and near misses are not.

Nothing here talks to a device. The addresses are examples, and the one program at the end has the shape of a real one
that changed the page in somebody's hand: it waited until the phone had lain still for 45 seconds.
"""
import json
import subprocess
import sys

import pytest

from claude_ops.hooks import held_devices as hook
from claude_ops.hooks import permission_request

PHONE = "192.0.2.10:5555"
CFG = {"devices": [{"name": "the phone", "serials": [PHONE], "code": ["phone_link.SERIAL"]}], "message": "Use the emulator."}


def run(command, cfg=CFG, cwd="/", **more):
    return hook.check({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), **more}, cfg)


@pytest.mark.parametrize("command", [
    f"adb -s {PHONE} shell input tap 100 200",
    f"adb -s {PHONE} shell input keyevent 224",
    f"adb -s{PHONE} shell 'input touchscreen swipe 1 2 3 4'",
    f"/opt/sdk/adb -s {PHONE} shell am start -n org.example.app/.Main",
    f"adb -s {PHONE} shell am start -a android.intent.action.VIEW -d 'example://item/1'",
    f"adb -s {PHONE} shell 'dumpsys power; am force-stop org.example.app'",
    f"adb -s {PHONE} shell monkey -p org.example.app 1",
    f"adb -s {PHONE} shell svc power stayon true",
    f"adb -s {PHONE} shell cmd statusbar expand-notifications",
    f"adb -s {PHONE} shell cmd input tap 1 2",
    f"adb -s {PHONE} shell cmd -w input keyevent 224",
    f"adb -s {PHONE} shell 'cmd activity start-activity -n org.example.app/.Main'",
    f"adb -s {PHONE} shell cmd package clear org.example.app",
    f"adb -s {PHONE} shell cmd window dismiss-keyguard",
    f"adb -s {PHONE} shell cmd power set-mode 1",
    f"python3 -c \"import os; os.system('adb -s {PHONE} shell cmd activity start -n org.example.app/.Main')\"",
    f"adb -s {PHONE} install -r app.apk",
    f"adb -s {PHONE} shell settings put system accelerometer_rotation 1",
    f"adb -s {PHONE} shell settings delete global airplane_mode_on",
    f"adb -s {PHONE} shell rm -rf /sdcard/Android/data/org.example.app",
    f"adb -s {PHONE} shell 'rm /sdcard/DCIM/Camera/a.jpg'",
    f"adb -s {PHONE} shell rm '/storage/emulated/0/*.mp4'",
    f"python3 -c \"import os; os.system('adb -s {PHONE} shell rm -r /sdcard/Pictures')\"",
    f"adb -s {PHONE} shell settings --user 0 put secure x 1",
    f"adb -s {PHONE} shell cmd settings put system a 1",
    f"adb -s {PHONE} shell 'cd /sdcard && rm -rf DCIM'",
    f"adb -s {PHONE} shell toybox rm -rf //sdcard/DCIM",
    f"adb -s {PHONE} shell rm -rf /",
    f"adb -s {PHONE} shell \"su -c 'rm -rf /sdcard/DCIM'\"",
    f"adb -s {PHONE} shell find /sdcard/DCIM -delete",
    f"adb -s {PHONE} reboot",
    "adb -s 192.0.2.10 shell input text hello",
    f"D={PHONE}; adb -s $D shell input tap 1 2",
    f"D={PHONE}\nadb connect $D\nadb -s \"$D\" shell input tap 1 2",
    f"for d in {PHONE} emulator-5554; do adb -s $d shell input tap 1 2; done",
    f"ANDROID_SERIAL={PHONE} adb shell input tap 1 2",
    f"export ANDROID_SERIAL={PHONE}; adb shell input tap 1 2",
    f"timeout 20 adb -s {PHONE} shell am start -n org.example.app/.Main",
    f"bash -c 'adb -s {PHONE} shell input tap 1 2'",
    f"claude-ops detach --log x.log -- adb -s {PHONE} shell input tap 1 2",
    f"echo ready && out=$(adb -s {PHONE} shell input tap 1 2)",
    f"claude-human android tap --serial {PHONE} --package org.example.app 1 2 --json",
    f"claude-human android launch --serial={PHONE} --package org.example.app",
    f"python3 -m claude_human android type --serial {PHONE} --package org.example.app hello",
    f"claude-human android install --serial {PHONE} app.apk --package org.example.app",
    f"python3 - <<'X'\nimport subprocess\nsubprocess.run(['adb', '-s', '{PHONE}', 'shell', 'input', 'tap', '1', '2'])\nX",
    f"python3 -c \"import os; os.system('adb -s {PHONE} shell input tap 1 2')\"",
    f"bash <<'X'\nadb -s {PHONE} shell input tap 1 2\nX",
    # the act on the standard input of the device's shell, or of this one
    f"adb -s {PHONE} shell <<'X'\ndumpsys power\ninput tap 1 2\nX",
    f"adb -s {PHONE} shell <<< 'input tap 1 2'",
    f"echo 'input tap 1 2' | adb -s {PHONE} shell",
    f"printf 'dumpsys power\\ninput tap 1 2\\n' | tee said.txt | adb -s {PHONE} shell",
    f"echo 'input tap 1 2' | adb -s {PHONE} shell sh",
    f"echo 'adb -s {PHONE} shell input tap 1 2' | bash",
])
def test_taking_the_phone_over_is_refused(command):
    said = run(command)
    assert said and "the phone" in said and said.endswith("Use the emulator.")


def test_a_long_form_is_named_as_it_was_typed():
    assert "cmd activity start-activity" in run(f"adb -s {PHONE} shell cmd activity start-activity -n org.example.app/.Main")


@pytest.mark.parametrize("command", [
    # reading it
    f"adb connect {PHONE}",
    f"adb -s {PHONE} shell dumpsys package org.example.app | grep versionName",
    f"adb -s {PHONE} shell 'dumpsys power | grep mWakefulness='",
    f"adb -s {PHONE} logcat -d | grep 'am start'",
    f"adb -s {PHONE} exec-out screencap -p > phone.png",
    f"adb -s {PHONE} shell wm size",
    f"adb -s {PHONE} shell pm path org.example.app",
    f"adb -s {PHONE} shell cmd package list packages",
    f"adb -s {PHONE} shell cmd package path org.example.app",
    f"adb -s {PHONE} shell cmd activity get-current-user",
    f"adb -s {PHONE} shell cmd window size",
    f"adb -s {PHONE} shell cmd power list-ambient-display-suppression-tokens",
    f"adb -s {PHONE} shell cmd -l",
    "adb -s emulator-5554 shell cmd input tap 1 2",
    f"adb -s {PHONE} shell dumpsys input",
    f"adb -s {PHONE} shell am broadcast -a org.example.app.LISTEN",
    f"adb -s {PHONE} shell settings get system screen_off_timeout",
    f"adb -s {PHONE} shell settings put system accelerometer_rotation 0",
    f"adb -s {PHONE} shell settings list system",
    f"adb -s {PHONE} shell rm /sdcard/screen.png",
    f"adb -s {PHONE} shell rm -f /data/local/tmp/server.jar",
    f"adb -s {PHONE} push a.txt /sdcard/a.txt",
    f"adb -s {PHONE} shell ls /sdcard/DCIM && rm -rf /sdcard/DCIM",
    "adb -s emulator-5554 shell rm -rf /sdcard/DCIM",
    f"adb -s {PHONE} shell find /sdcard/DCIM -name '*.jpg'",
    f"adb -s {PHONE} shell 'cd /data/local/tmp && rm -rf trial'",
    # the same words about this machine or another one, in a program that also names the phone
    f"python3 - <<'X'\nimport os\nP = '{PHONE}'\nos.system('rm -rf /storage/work/tmp')\nX",
    f"python3 - <<'X'\nimport subprocess\nP = '{PHONE}'\nsubprocess.run(['ssh', 'nas', 'rm -rf /storage/old'])\nX",
    f"python3 - <<'X'\nP = '{PHONE}'\nprint('settings put it back')\nX",
    f"adb -s {PHONE} pull /sdcard/input/tap.txt",
    f"claude-human android is-free --serial {PHONE}",
    f"D={PHONE}; claude-human android tap --help",
    f"claude-human android read --serial {PHONE} --package org.example.app --json",
    f"claude-human android install --serial {PHONE} app.apk --package org.example.app --only-when-free",
    f"echo 'dumpsys power' | adb -s {PHONE} shell",
    f"echo 'input tap 1 2' | adb -s {PHONE} shell 'cat > /sdcard/x.txt'",
    f"echo 'input tap 1 2' > x.txt; adb -s {PHONE} shell dumpsys power",
    f"echo 'input tap 1 2' | wc -c; adb -s {PHONE} shell",
    # another device
    "echo 'input tap 1 2' | adb -s emulator-5554 shell",
    f"adb connect {PHONE}; adb -s emulator-5554 shell <<'X'\ninput tap 1 2\nX",
    "python3 - <<'X'\n# not on 192.0.2.10:5555\nimport os\nos.system('adb -s emulator-5554 shell input tap 1 2')\nX",
    "adb -s emulator-5554 shell input tap 1 2",
    "adb -e shell input tap 1 2",
    "adb -s 192.0.2.101:5555 shell input keyevent 224",
    "adb -s 192.0.2.1:5555 shell am start -n org.example.tv/.Main",
    "D=192.0.2.44:5555; adb -s $D shell input keyevent KEYCODE_WAKEUP",
    "ANDROID_SERIAL=emulator-5554 adb shell input tap 1 2",
    f"adb -s emulator-5554 shell input text {PHONE}",
    "claude-human android tap --serial emulator-5554 --package org.example.app 1 2",
    "adb -s $TV shell input keyevent 26",
    # a text that only holds the words
    f"echo 'adb -s {PHONE} shell input keyevent 224'",
    f"git commit -m 'never run adb -s {PHONE} shell input tap'",
    f"send --text \"Please never write adb -s {PHONE} shell am start -n org.example.app/.Main\"",
    f"cat > note.md <<'X'\nadb -s {PHONE} shell input tap 1 2\nX",
    f"cat > later.sh <<'X'\nadb -s {PHONE} shell input tap 1 2\nX",
    f"grep -rn 'adb -s {PHONE} shell input' .",
    f"python3 - <<'X'\nprint('the phone is {PHONE}')\nprint('input is read from a file, and am starts at nine')\nX",
    f"python3 - <<'X'\n'''adb -s {PHONE} shell input tap 1 2'''\nX",
    "python3 -c \"print('adb -s emulator-5554 shell input tap 1 2')\"",
])
def test_near_misses_go_through(command):
    assert run(command) is None


def test_an_act_that_names_no_device_is_asked_to_name_one():
    said = run("adb shell input tap 1 2")
    assert "names no device" in said and "-s" in said


SCRIPT = """#!/bin/bash
D={serial}
act() {{ adb -s $D shell input "$@"; }}
while ! adb -s $D shell dumpsys window | grep -q isKeyguardShowing=false; do sleep 5; done
act tap 100 200
"""

# the shape of the program of a real night, with an invented address and app
WATCHER = '''#!/usr/bin/env python3
"""Waits until the phone lies still for 45 s, then opens a message and goes back. Touches nothing while it is used."""
import subprocess, sys, time
D, P, STILL = "192.0.2.10:5555", "org.example.app", 45
def sh(cmd): return subprocess.run(["adb", "-s", D, "shell", cmd], capture_output=True, text=True).stdout
def still(): return "mWakefulness=Awake" in sh("dumpsys power | grep mWakefulness=")
def link(x): sh(f"am start -a android.intent.action.VIEW -p {P} -d '{x}'")
while not still(): time.sleep(8)
for i in sys.argv[1:]: link(f"example://item/{i}"); time.sleep(6)
sh("input keyevent KEYCODE_BACK")
'''


def test_a_script_is_judged_when_it_is_started(tmp_path):
    f = tmp_path / "x.sh"
    f.write_text(SCRIPT.format(serial=PHONE))
    f.chmod(0o755)
    for command in ("bash x.sh", "./x.sh", f"nohup {f} > x.log 2>&1 &", f"claude-ops detach --log x.log -- /bin/bash {f}"):
        said = run(command, cwd=tmp_path)
        assert said and "input" in said and "x.sh" in said, command
    assert run("cat x.sh; bash -n other.sh; cp x.sh y.sh", cwd=tmp_path) is None
    f.write_text(SCRIPT.format(serial="emulator-5554"))
    assert run("bash x.sh", cwd=tmp_path) is None


def test_a_script_that_connects_and_then_names_no_device(tmp_path):
    f = tmp_path / "x.sh"
    f.write_text(f"adb connect {PHONE}\nadb shell input tap 1 2\n")
    for command in ("bash x.sh", "source x.sh", ". ./x.sh", "bash < x.sh"):
        assert "the phone" in (run(command, cwd=tmp_path) or ""), command
    for text in (f"adb connect {PHONE}\nadb shell dumpsys power\n", "adb shell input tap 1 2\n",
                 f"# never {PHONE}\nadb -s emulator-5554 shell input tap 1 2\n",
                 f"# never {PHONE}\nexport ANDROID_SERIAL=emulator-5554\nadb shell input tap 1 2\n"):
        f.write_text(text)
        assert run("bash x.sh", cwd=tmp_path) is None, text


def test_a_file_handed_to_the_shell_of_the_device(tmp_path):
    (tmp_path / "taps.txt").write_text("input tap 1 2\n")
    assert run(f"adb -s {PHONE} shell < taps.txt", cwd=tmp_path)
    (tmp_path / "taps.txt").write_text("dumpsys power\n")
    assert run(f"adb -s {PHONE} shell < taps.txt", cwd=tmp_path) is None


def test_a_script_that_is_given_the_device_is_judged_too(tmp_path):
    (tmp_path / "x.sh").write_text(SCRIPT.format(serial="$1"))
    assert run(f"bash x.sh {PHONE}", cwd=tmp_path)
    assert run("bash x.sh emulator-5554", cwd=tmp_path) is None


def test_the_program_that_waited_until_the_phone_lay_still(tmp_path):
    (tmp_path / "watch.py").write_text(WATCHER)
    said = run("python3 watch.py 7", cwd=tmp_path)
    assert "`am start (in watch.py)`" in said and "somebody may be holding it" in said
    only_reads = "\n".join(line for line in WATCHER.splitlines() if "link" not in line and "input" not in line)
    (tmp_path / "watch.py").write_text(only_reads)
    assert run("python3 watch.py 7", cwd=tmp_path) is None


def test_a_program_that_names_the_device_by_its_code_name(tmp_path):
    (tmp_path / "x.py").write_text("import phone_link\nphone_link.shell(phone_link.SERIAL, 'am', 'force-stop', 'org.example.app')\n")
    assert "am force-stop" in run("python3 x.py", cwd=tmp_path)
    (tmp_path / "x.py").write_text("import tv_link\ntv_link.shell(tv_link.SERIAL, 'am', 'force-stop', 'org.example.app')\n")
    assert run("python3 x.py", cwd=tmp_path) is None


def test_a_program_the_commit_holds_goes_through(tmp_path):
    (tmp_path / "x.sh").write_text(SCRIPT.format(serial=PHONE))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert run("bash x.sh", cwd=tmp_path)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=x", "-c", "user.email=x@example.org"]
    subprocess.run([*git, "add", "x.sh"], check=True)
    assert run("bash x.sh", cwd=tmp_path), "added and not committed, so nobody has read it"
    subprocess.run([*git, "commit", "-q", "--no-verify", "-m", "x"], check=True)
    assert run("bash x.sh", cwd=tmp_path) is None


def asker(tmp_path, answer):
    f = tmp_path / "ask.py"
    f.write_text(f"import json, sys\nopen({str(tmp_path / 'asked')!r}, 'w').write(sys.stdin.read())\n{answer}\n")
    return {**CFG, "verify": [sys.executable, str(f)]}


def test_what_the_person_allowed_goes_through_and_the_question_says_who_asks(tmp_path):
    command = f"adb -s {PHONE} shell am start -n org.example.app/.Main"
    assert run(command, asker(tmp_path, "print('allow')"), session_id="s-1") is None
    asked = json.loads((tmp_path / "asked").read_text())
    assert (asked["session_id"], asked["device"], asked["act"]) == ("s-1", "the phone", "am start")
    assert asked["apps"] == ["org.example.app"]
    run(f"adb -s {PHONE} shell am start -a android.intent.action.VIEW -p org.example.two -d example://a.b", asker(tmp_path, "1"))
    assert json.loads((tmp_path / "asked").read_text())["apps"] == ["org.example.two"]
    run(f"adb -s {PHONE} shell input tap 1 2 > pic.png", asker(tmp_path, "1"))
    assert json.loads((tmp_path / "asked").read_text())["apps"] == []


@pytest.mark.parametrize("answer", ["print('no session is open'); sys.exit(1)", "print('perhaps')"])
def test_any_other_answer_refuses(tmp_path, answer):
    why = run(f"adb -s {PHONE} shell input tap 1 2", asker(tmp_path, answer))
    assert "nothing allows it now" in why and "could not be read" not in why


@pytest.mark.parametrize("answer", ["raise SystemExit(3)", "1/0", "import time; time.sleep(30)"])
def test_a_question_without_an_answer_refuses_and_does_not_say_that_the_person_said_no(tmp_path, answer, monkeypatch):
    if "sleep" in answer:
        monkeypatch.setattr(permission_request, "VERIFY_S", 0.5)
    why = run(f"adb -s {PHONE} shell input tap 1 2", asker(tmp_path, answer))
    assert "could not be read" in why and "Try again" in why and "nothing allows it now" not in why


def test_a_tunnel_is_known_by_its_port_and_a_wireless_name_by_its_serial():
    cfg = {"devices": [{"name": "the phone", "serials": [PHONE, "localhost:15555", "R5CT10ABCDE"]}]}
    for serial in ("localhost:15555", "R5CT10ABCDE", "adb-R5CT10ABCDE-x7Kq2p._adb-tls-connect._tcp"):
        assert "takes over the phone" in run(f"adb -s {serial} shell input tap 1 2", cfg), serial
    for serial in ("localhost:16666", "localhost:5555", "adb-R5CT10ABCDF-x7Kq2p._adb-tls-connect._tcp", "R5CT10ABCDEF"):
        assert run(f"adb -s {serial} shell input tap 1 2", cfg) is None, serial


def test_without_a_device_in_the_settings_nothing_is_refused():
    for cfg in ({}, {"devices": []}, {"devices": "x"}, {"devices": [{"name": "x"}]}):
        assert run(f"adb -s {PHONE} shell input tap 1 2", cfg) is None


def test_a_call_of_another_tool_goes_through():
    assert hook.check({"tool_name": "Write", "tool_input": {"command": f"adb -s {PHONE} shell input tap 1 2"}}, CFG) is None


def test_the_hook_as_the_chain_runs_it(tmp_path):
    (tmp_path / "c.json").write_text(json.dumps(CFG))
    safe = ["-P"] if sys.version_info >= (3, 11) else []   # -P (no script folder on the path) is 3.11's
    for command, code in ((f"adb -s {PHONE} shell input tap 1 2", 2), (f"adb -s {PHONE} shell getprop", 0)):
        got = subprocess.run([sys.executable, *safe, "-m", "claude_ops.hooks.held_devices", "--config", str(tmp_path / "c.json")],
                             input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}), capture_output=True, text=True, check=False)
        assert got.returncode == code and got.stderr.startswith("Blocked: ") == (code == 2)
