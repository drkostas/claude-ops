import json
import os
import stat

import pytest

from claude_ops import config, mcp_park


def _files(tmp_path, servers, parked=None, extra=None):
    cfg, prk = tmp_path / "claude.json", tmp_path / "parked.json"
    cfg.write_text(json.dumps({"theme": "dark", "mcpServers": servers, **(extra or {})}, indent=2) + "\n")
    if parked is not None:
        prk.write_text(json.dumps(parked))
    return cfg, prk


def _def(name):
    return {"type": "stdio", "command": "run", "args": [name], "env": {"KEY": f"k-{name}"}}


def test_park_moves_servers_out_of_the_configuration_and_keeps_everything_else(tmp_path):
    cfg, prk = _files(tmp_path, {n: _def(n) for n in ("a", "b", "c")})
    moved = mcp_park.park(["b", "c", "nope"], config_path=cfg, parked_path=prk)
    assert moved == ["b", "c"]
    data = json.loads(cfg.read_text())
    assert list(data["mcpServers"]) == ["a"] and data["theme"] == "dark"
    assert mcp_park.parked(prk) == {"b": _def("b"), "c": _def("c")}
    assert stat.S_IMODE(os.stat(prk).st_mode) == 0o600   # definitions hold keys


def test_park_of_nothing_writes_nothing(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a")})
    before = cfg.stat().st_mtime_ns
    assert mcp_park.park(["nope"], config_path=cfg, parked_path=prk) == []
    assert cfg.stat().st_mtime_ns == before and not prk.exists()


def test_unpark_and_keep_only_and_definitions(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a"), "b": _def("b")}, parked={"c": _def("c"), "a": {"old": 1}})
    # a configured server wins over a parked one of the same name
    assert mcp_park.definitions(cfg, prk) == {"c": _def("c"), "a": _def("a"), "b": _def("b")}
    assert mcp_park.unpark(["c"], config_path=cfg, parked_path=prk) == ["c"]
    assert sorted(mcp_park.configured(cfg)) == ["a", "b", "c"] and "c" not in mcp_park.parked(prk)
    assert mcp_park.keep_only(["a"], config_path=cfg, parked_path=prk) == ["b", "c"]
    assert list(mcp_park.configured(cfg)) == ["a"]
    # unpark also dropped the parked "a", since "a" is configured; keep_only then parked b and c
    assert sorted(mcp_park.parked(prk)) == ["b", "c"]


def test_put_keeps_a_definition_parked_and_writes_only_a_change(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a")}, parked={"b": _def("b")})
    assert mcp_park.put({"c": _def("c")}, parked_path=prk) == ["c"]
    assert mcp_park.parked(prk) == {"b": _def("b"), "c": _def("c")}
    assert stat.S_IMODE(os.stat(prk).st_mode) == 0o600   # definitions hold keys
    before = prk.stat().st_mtime_ns
    assert mcp_park.put({"c": _def("c")}, parked_path=prk) == []
    assert prk.stat().st_mtime_ns == before              # the same definition again writes nothing
    newer = {**_def("c"), "args": ["c", "--v2"]}
    assert mcp_park.put({"c": newer}, parked_path=prk) == ["c"]
    assert mcp_park.parked(prk) == {"b": _def("b"), "c": newer}
    assert list(mcp_park.configured(cfg)) == ["a"]       # the configuration is not touched


def test_update_json_starts_again_when_another_program_wrote_and_keeps_a_backup(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"n": 1}) + "\n")
    calls = []

    def change(data):
        calls.append(data["n"])
        if len(calls) == 1:   # another program writes while this one builds its change
            path.write_text(json.dumps({"n": 2, "theirs": True}) + "\n")
        data["mine"] = True
        return data

    out = config.update_json(path, change, backup=tmp_path / "c.bak")
    assert calls == [1, 2] and out["changed"]
    assert json.loads(path.read_text()) == {"n": 2, "theirs": True, "mine": True}   # their write kept
    # the backup holds exactly what this write replaced: their version, not the first one read
    assert json.loads((tmp_path / "c.bak").read_text()) == {"n": 2, "theirs": True}


def test_update_json_gives_up_without_writing_when_the_file_never_holds_still(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"n": 0}))

    def change(data):
        path.write_text(json.dumps({"n": data["n"] + 1}))
        return {**data, "mine": True}

    with pytest.raises(config.ConfigChanged):
        config.update_json(path, change, tries=3)
    assert "mine" not in json.loads(path.read_text())


def test_update_json_refuses_a_file_that_is_not_an_object(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("[1, 2]")
    with pytest.raises(ValueError):
        config.update_json(path, lambda d: d)


def test_cli_lists_parks_and_keeps(tmp_path, capsys):
    cfg, prk = _files(tmp_path, {n: _def(n) for n in ("a", "b", "c")})
    base = ["--config", str(cfg), "--parked", str(prk), "--no-backup"]
    assert mcp_park.main(base + ["keep", "a"]) == 0
    assert json.loads(capsys.readouterr().out)["moved"] == ["b", "c"]
    assert mcp_park.main(base + ["list"]) == 0
    assert json.loads(capsys.readouterr().out) == {"configured": ["a"], "parked": ["b", "c"]}
    assert mcp_park.main(base + ["unpark", "b"]) == 0
    assert sorted(mcp_park.configured(cfg)) == ["a", "b"]


def test_set_command_points_a_parked_server_at_another_command_and_keeps_its_keys(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a")}, parked={"b": _def("b"), "c": _def("c")})
    before = cfg.read_bytes()
    assert mcp_park.set_command("b", "/opt/b/bin/b", ["--tools", "x"], config_path=cfg, parked_path=prk) == ["parked"]
    assert mcp_park.parked(prk) == {"b": {**_def("b"), "command": "/opt/b/bin/b", "args": ["--tools", "x"]},
                                    "c": _def("c")}
    assert stat.S_IMODE(os.stat(prk).st_mode) == 0o600   # definitions hold keys
    assert cfg.read_bytes() == before                    # the configuration is not touched
    stamp = prk.stat().st_mtime_ns
    assert mcp_park.set_command("b", "/opt/b/bin/b", ["--tools", "x"], config_path=cfg, parked_path=prk) == []
    assert prk.stat().st_mtime_ns == stamp               # the same command again writes nothing


def test_set_command_changes_a_configured_server_in_place_with_a_backup(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a"), "b": _def("b")}, parked={"a": _def("a")})
    bak = tmp_path / "claude.json.bak"
    assert mcp_park.set_command("a", "a-server", [], config_path=cfg, parked_path=prk, backup=bak) == [
        "configured", "parked"]                          # both files held a definition, so both change
    data = json.loads(cfg.read_text())
    assert data["theme"] == "dark" and data["mcpServers"]["b"] == _def("b")
    assert data["mcpServers"]["a"] == {**_def("a"), "command": "a-server", "args": []}
    assert mcp_park.parked(prk)["a"] == {**_def("a"), "command": "a-server", "args": []}
    assert json.loads(bak.read_text())["mcpServers"]["a"] == _def("a")


def test_set_command_refuses_an_unknown_server_and_an_empty_command(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a")})
    with pytest.raises(KeyError):
        mcp_park.set_command("nope", "x", config_path=cfg, parked_path=prk)
    with pytest.raises(ValueError):
        mcp_park.set_command("a", "", config_path=cfg, parked_path=prk)
    assert not prk.exists() and mcp_park.configured(cfg) == {"a": _def("a")}


def test_cli_command_takes_the_new_command_after_a_double_dash(tmp_path, capsys):
    cfg, prk = _files(tmp_path, {"a": _def("a")}, parked={"b": _def("b")})
    base = ["--config", str(cfg), "--parked", str(prk), "--no-backup"]
    assert mcp_park.main(base + ["command", "b", "--", "/opt/b/bin/b", "--tools", "x", "y"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"server": "b", "command": ["/opt/b/bin/b", "--tools", "x", "y"], "changed": ["parked"],
                   "backup": None}
    assert mcp_park.parked(prk)["b"] == {**_def("b"), "command": "/opt/b/bin/b", "args": ["--tools", "x", "y"]}
    assert mcp_park.main(base + ["command", "nope", "--", "x"]) == 1
    assert "no server named 'nope'" in capsys.readouterr().err
    for wrong in (["command", "b"], ["command", "b", "--"], ["command", "--", "x"], ["park", "a", "--", "x"]):
        with pytest.raises(SystemExit) as e:
            mcp_park.main(base + wrong)
        assert e.value.code == 2, wrong
    assert mcp_park.parked(prk)["b"]["args"] == ["--tools", "x", "y"] and list(mcp_park.configured(cfg)) == ["a"]


def _http(url="http://127.0.0.1:9000/mcp", token="t-1"):
    return {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {token}"}}


def test_set_definition_moves_a_server_to_http_where_it_is_kept(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a"), "b": _def("b")}, parked={"a": _def("a")})
    bak = tmp_path / "claude.json.bak"
    assert mcp_park.set_definition("a", _http(), config_path=cfg, parked_path=prk, backup=bak) == [
        "configured", "parked"]
    data = json.loads(cfg.read_text())
    assert data["theme"] == "dark" and data["mcpServers"] == {"a": _http(), "b": _def("b")}
    assert mcp_park.parked(prk)["a"] == _http()           # the whole definition, no stdio field left behind
    assert json.loads(bak.read_text())["mcpServers"]["a"] == _def("a")
    assert mcp_park.set_definition("a", _http(), config_path=cfg, parked_path=prk) == []
    assert mcp_park.set_definition("a", _def("a"), config_path=cfg, parked_path=prk) == ["configured", "parked"]


def test_set_definition_refuses_what_claude_code_cannot_start(tmp_path):
    cfg, prk = _files(tmp_path, {"a": _def("a")})
    with pytest.raises(KeyError):
        mcp_park.set_definition("nope", _http(), config_path=cfg, parked_path=prk)
    for wrong, said in (([], "JSON object"), ({"type": "ws", "url": "x"}, "is not one of"),
                        ({"type": "http"}, "needs a url"), ({"command": ""}, "needs a command"),
                        ({**_http(), "headers": {"Authorization": 5}}, "headers is an object of strings")):
        with pytest.raises(ValueError, match=said):
            mcp_park.set_definition("a", wrong, config_path=cfg, parked_path=prk)
    assert not prk.exists() and mcp_park.configured(cfg) == {"a": _def("a")}


def test_cli_define_reads_the_definition_from_stdin_and_never_prints_it(tmp_path, capsys, monkeypatch):
    import io
    cfg, prk = _files(tmp_path, {"a": _def("a")})
    base = ["--config", str(cfg), "--parked", str(prk), "--no-backup"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_http(token="secret-123"))))
    assert mcp_park.main(base + ["define", "a"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"server": "a", "type": "http", "changed": ["configured"], "backup": None}
    assert "secret-123" not in out and mcp_park.configured(cfg)["a"] == _http(token="secret-123")
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))
    assert mcp_park.main(base + ["define", "a"]) == 1 and "not JSON" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_http())))
    assert mcp_park.main(base + ["define", "nope"]) == 1 and "no server named 'nope'" in capsys.readouterr().err
    for wrong in (["define"], ["define", "a", "b"], ["define", "a", "--", "x"]):
        with pytest.raises(SystemExit) as e:
            mcp_park.main(base + wrong)
        assert e.value.code == 2, wrong
