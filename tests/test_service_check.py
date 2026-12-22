"""Readings of a service. Only throwaway listeners the test opens are connected to."""
import os
import plistlib
import shutil
import socket
import subprocess
import tempfile

import pytest

from claude_ops import service_check as sc


def _run(out="", code=0):
    return lambda *a, **k: subprocess.CompletedProcess(a, code, stdout=out, stderr="")


def test_a_listening_port_is_up():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1)
    try:
        r = sc.check(sc.Spec("t", port=s.getsockname()[1]), run=_run())
    finally:
        s.close()
    assert (r.state, r.answers) == (sc.UP, True)


def test_a_closed_port_is_down():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    r = sc.check(sc.Spec("t", port=port), run=_run())
    assert (r.state, r.answers) == (sc.DOWN, False)


def test_a_unix_socket_is_read_the_same_way():
    d = tempfile.mkdtemp(dir="/tmp")
    path = os.path.join(d, "s")
    s = socket.socket(socket.AF_UNIX); s.bind(path); s.listen(1)
    try:
        assert sc.check(sc.Spec("t", socket_path=path), run=_run()).state == sc.UP
        s.close()
        assert sc.check(sc.Spec("t", socket_path=path), run=_run()).state == sc.DOWN
    finally:
        s.close()
        shutil.rmtree(d, ignore_errors=True)


def test_nothing_to_ask_is_unknown_and_never_down():
    assert sc.check(sc.Spec("t", label="x"), run=_run("pid = 5")).state == sc.UNKNOWN


def test_launchd_running_does_not_make_a_silent_service_up():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    r = sc.check(sc.Spec("t", label="x", domain="system", port=port), run=_run("state = running\n\tpid = 99\n"))
    assert (r.launchd, r.state) == ("running", sc.DOWN)


def test_launchd_states():
    assert sc.launchd_state(sc.Spec("t", label="x"), _run("pid = 7")) == "running"
    assert sc.launchd_state(sc.Spec("t", label="x"), _run("state = waiting")) == "waiting"
    assert sc.launchd_state(sc.Spec("t", label="x"), _run("", 113)) == "not loaded"
    assert sc.launchd_state(sc.Spec("t", label="x"), _run("", 1)) is None
    assert sc.launchd_state(sc.Spec("t"), _run()) is None


def test_a_port_and_a_socket_together_are_refused():
    with pytest.raises(ValueError):
        sc.answers(sc.Spec("t", port=1, socket_path="/x"))


def _http_server(status):
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status if self.path == "/health" else 404)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.mark.parametrize("status,expected", [(200, True), (204, True), (500, False)])
def test_an_http_path_answers_only_on_a_2xx_status(status, expected):
    srv = _http_server(status)
    try:
        spec = sc.Spec("web", port=srv.server_port, http_path="/health")
        assert sc.answers(spec, timeout=2) is expected
    finally:
        srv.shutdown()
        srv.server_close()


def test_an_unknown_http_path_is_down():
    srv = _http_server(200)
    try:
        assert sc.answers(sc.Spec("web", port=srv.server_port, http_path="/other"), timeout=2) is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_listener_that_never_speaks_http_is_down_for_an_http_path():
    # a port forward to a dead program accepts the connection and then says nothing
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    try:
        spec = sc.Spec("fwd", port=s.getsockname()[1], http_path="/health")
        assert sc.answers(spec, timeout=0.5) is False
        assert sc.answers(sc.Spec("fwd", port=s.getsockname()[1]), timeout=0.5) is True
    finally:
        s.close()


def test_an_http_path_without_a_port_is_refused():
    with pytest.raises(ValueError):
        sc.answers(sc.Spec("x", socket_path="/tmp/none.sock", http_path="/health"))


def test_a_reply_that_is_not_http_reads_false_and_never_raises():
    import threading
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)

    def serve():
        c, _ = s.accept()
        c.recv(4096)
        c.sendall(b"SSH-2.0-test\r\n")
        c.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        assert sc.answers(sc.Spec("ssh", port=s.getsockname()[1], http_path="/health"), timeout=2) is False
    finally:
        s.close()


def test_a_proxy_in_the_environment_is_not_used(monkeypatch):
    srv = _http_server(200)
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{dead_port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{dead_port}")
    try:
        assert sc.answers(sc.Spec("web", port=srv.server_port, http_path="/health"), timeout=2) is True
    finally:
        srv.shutdown()
        srv.server_close()


# what `launchctl print` answers for one service: tabs, blocks in braces, and a second environment block launchd adds
PRINTED = """gui/501/com.example.web = {
	active count = 1
	path = /Users/you/Library/LaunchAgents/com.example.web.plist
	state = running

	program = /usr/bin/python3
	arguments = {
		/usr/bin/python3
		-m
		web = main
	}

	working directory = /srv/web

	stdout path = /tmp/web.log
	stderr path = /tmp/web.log
	default environment = {
		PATH => /usr/bin:/bin:/usr/sbin:/sbin
	}

	environment = {
		OSLogRateLimit => 64
		PATH => /opt/bin:/usr/bin
		XPC_SERVICE_NAME => com.example.web
	}

	pid = 4242
	spawn type = daemon (3)
	run interval = 60 seconds

	properties = runatload | inferred program | system service
}
"""
FILE = {"Label": "com.example.web", "ProgramArguments": ["/usr/bin/python3", "-m", "web = main"], "WorkingDirectory": "/srv/web",
        "StandardOutPath": "/tmp/web.log", "StandardErrorPath": "/tmp/web.log", "EnvironmentVariables": {"PATH": "/opt/bin:/usr/bin"},
        "StartInterval": 60, "RunAtLoad": True}


def test_a_service_loaded_from_the_file_as_it_is_has_no_difference():
    assert sc.changed_since_load(FILE, PRINTED) == []


@pytest.mark.parametrize("key, value", [
    ("ProcessType", "Interactive"), ("StartInterval", 300), ("ProgramArguments", ["/usr/bin/python3", "-m", "other"]),
    ("EnvironmentVariables", {"PATH": "/usr/bin"}), ("EnvironmentVariables", {"PATH": "/opt/bin:/usr/bin", "PORT": "1"}),
    ("WorkingDirectory", "/srv/new"), ("StandardErrorPath", "/tmp/err.log"), ("KeepAlive", True)])
def test_a_key_written_after_the_load_is_named(key, value):
    assert sc.changed_since_load({**FILE, key: value}, PRINTED) == [key]


def test_a_key_the_file_lost_is_named():
    assert sc.changed_since_load({k: v for k, v in FILE.items() if k not in ("StartInterval", "EnvironmentVariables")},
                                 PRINTED) == ["EnvironmentVariables", "StartInterval"]


def test_the_types_launchd_treats_alike_are_no_difference():
    # it shows one spawn type for every type but Interactive, and nothing for a KeepAlive made of conditions
    assert sc.changed_since_load({**FILE, "ProcessType": "Standard", "KeepAlive": {"Crashed": True}}, PRINTED) == []
    assert sc.changed_since_load({**FILE, "ProcessType": "Interactive"}, PRINTED.replace("daemon (3)", "interactive (4)")) == []


def test_a_service_that_stays_up_is_read_from_its_properties():
    up = PRINTED.replace("properties = ", "properties = keepalive | ")
    assert sc.loaded_job(up)["KeepAlive"] is True and sc.changed_since_load({**FILE, "KeepAlive": True}, up) == []


@pytest.mark.skipif(not shutil.which("launchctl"), reason="needs launchd")
def test_launchd_s_own_words_are_read():
    label = f"com.example.claude-ops-test-{os.getpid()}"
    d = tempfile.mkdtemp(dir="/tmp")
    path = os.path.join(d, f"{label}.plist")
    plist = {"Label": label, "ProgramArguments": ["/usr/bin/true", "a b"], "EnvironmentVariables": {"ONE": "x => y"},
             "StartInterval": 86400, "WorkingDirectory": d, "ProcessType": "Interactive"}
    with open(path, "wb") as f:
        plistlib.dump(plist, f)
    domain = f"gui/{os.getuid()}"
    if subprocess.run(["launchctl", "bootstrap", domain, path], capture_output=True, timeout=60).returncode:
        shutil.rmtree(d, ignore_errors=True)
        pytest.skip("no login session to load a service into")
    try:
        text = subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True, text=True, timeout=60).stdout
        assert sc.changed_since_load(plist, text) == []
        assert sc.changed_since_load({**plist, "StartInterval": 60, "ProcessType": "Standard"}, text) == ["ProcessType", "StartInterval"]
    finally:
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True, timeout=60)
        shutil.rmtree(d, ignore_errors=True)
