"""Each form, over calls that must be held and near misses that must pass."""
from pathlib import Path

from claude_ops.hooks import flows

DATA = Path(__file__).parent / "data"


def test_every_call_of_the_table_has_its_result(capsys, monkeypatch):
    monkeypatch.chdir(Path(__file__).parents[1])  # the git cases name a file of this repository
    assert flows.run_cases(flows.load(str(DATA / "command_forms.json")), str(DATA / "command_forms.jsonl")) == 0, \
        capsys.readouterr().out
