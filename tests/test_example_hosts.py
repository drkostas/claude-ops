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


KEY = "ghp_" + "a1B2" * 9


@pytest.mark.parametrize("address", [
    f"https://{KEY}:x-oauth-basic@example.com/r", f"https://u:{KEY}@localhost/r", f"https://{KEY}:x-oauth@127.0.0.1",
    f"a://u:{PASSWORD}@example.com,db.real.io/x", f"a://u:{PASSWORD}@example.com:1,db.real.io:2",
    f"a://u:{PASSWORD}@example.com?host=db.real.io", f"a://u:{PASSWORD}@db.test/x?hostaddr=192.0.2.9",
    f"'a://u:{PASSWORD}@example.com'.real.io", f"a://u:{PASSWORD}@example.com`cat h`",
    f"a://u:{PASSWORD}@example.com\\\n.real.io"])
def test_no_way_to_a_real_place_or_a_real_key_passes(address):
    assert held(f"echo {address}")


@pytest.mark.parametrize("text", [
    f'psql "a://u:{PASSWORD}@db.example.com"', f"x = ['a://u:{PASSWORD}@db.test']", f"see `a://u:{PASSWORD}@example.com`."])
def test_an_example_address_in_quotes_passes(text):
    assert not held(text)
