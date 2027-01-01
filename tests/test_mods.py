"""The add-ons for Claude Code that ship with the package: each folder is complete, installed with it, and changes nothing until it is set."""
import json
from pathlib import Path

import pytest

import claude_ops

ROOT = Path(claude_ops.__file__).parent
MODS = sorted(p for p in (ROOT / "mods").iterdir() if (p / ".claude-plugin").is_dir())


def test_each_folder_holds_what_claude_code_loads():
    assert [m.name for m in MODS] == ["waiting-tools"]
    for m in MODS:
        about = json.loads((m / ".claude-plugin" / "plugin.json").read_text())
        assert about["name"] == m.name
        for module in json.loads((m / "hooks" / "hooks.json").read_text())["modules"]:
            assert (m / "hooks" / module).is_file()


def test_the_package_installs_the_files():
    tomllib = pytest.importorskip("tomllib")  # Python 3.11
    data = tomllib.loads((ROOT.parents[1] / "pyproject.toml").read_text())
    globs = data["tool"]["setuptools"]["package-data"]["claude_ops"]
    for m in MODS:
        for part in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.ts"):
            assert any((ROOT / f"mods/{m.name}/{part}") in ROOT.glob(g) for g in globs), part


def test_no_tool_waits_until_the_person_names_one():
    about = json.loads((ROOT / "mods/waiting-tools/.claude-plugin/plugin.json").read_text())
    assert about["userConfig"]["tools"]["default"] == ""
