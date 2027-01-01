"""A password in an address of a host that is reserved for examples is no key."""
import pytest

from claude_ops.hooks import secrets_shown
from claude_ops.hooks.flows import Call

PASSWORD = "Xk29" + "fjQpL7"  # joined at run time, so that no scanner takes this file for a leak


def held(text):
    call = Call({"tool_name": "Bash", "tool_input": {"command": text}, "hook_event_name": "PreToolUse"})
    return secrets_shown.key_in_text(call) is not None


@pytest.mark.parametrize("address", [
    "db.example.com/x", "example.org:5432", "a.b.example.net?x=1", "db.test/x", "host.invalid", "mail.example"])
def test_an_example_host_passes(address):
    assert not held(f"echo 'postgres://u:{PASSWORD}@{address}'")


@pytest.mark.parametrize("address", [
    "db.elsewhere.io/x", "example.com.evil.net", "localexample.com", "examplexcom", "evil.net/example.com",
    "evil.net?h=example.com"])
def test_another_host_is_judged_as_before(address):
    assert held(f"echo 'postgres://u:{PASSWORD}@{address}'")


def test_the_user_part_is_not_the_host():
    assert held(f"echo 'postgres://example.com:{PASSWORD}@db.elsewhere.io'")


def test_another_address_or_key_on_the_line_still_counts():
    assert held(f"echo 'a://u:{PASSWORD}@example.com b://u:{PASSWORD}@db.elsewhere.io'")
    assert held("echo 'https://u:ghp_" + "a1B2" * 9 + "@example.com'")
