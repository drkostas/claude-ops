import subprocess

import pytest

from claude_ops import github_remote as gr

#: every form a remote address of one repository is written in, with the owner and name it names.
#: The older readers this module replaced disagreed on five of the first eleven.
FORMS = [
    ("https://github.com/example-owner/app.git", "example-owner/app"),
    ("git@github.com:example-owner/app.git", "example-owner/app"),
    ("https://github.com/example-owner/app", "example-owner/app"),
    ("https://github.com/example-owner/app/", "example-owner/app"),
    ("ssh://git@github.com/example-owner/app.git", "example-owner/app"),
    ("https://x-access-token@github.com/example-owner/app.git", "example-owner/app"),
    ("https://github.com/Example-Owner/Mixed_Case.git", "Example-Owner/Mixed_Case"),
    ("git://github.com/example-owner/app.git", "example-owner/app"),
    ("https://github.com//example-owner/app.git", "example-owner/app"),
    ("https://github.com/example-owner/app.git/", "example-owner/app"),
    ("https://gitlab.com/example-owner/app.git", None),
    # and the forms none of the eleven covered
    ("github.com:example-owner/app.git", "example-owner/app"),
    ("ssh://git@github.com:22/example-owner/app.git", "example-owner/app"),
    ("git+https://github.com/example-owner/app.git#readme", "example-owner/app"),
    ("https://user:secret@GitHub.com/example-owner/app.git", "example-owner/app"),
    ("  https://github.com/example-owner/app.git\n", "example-owner/app"),
    ("https://github.com/example-owner/app.v2.git", "example-owner/app.v2"),
]

#: addresses that look like one of a GitHub repository and are not: each must read as None
NEAR_MISSES = [
    "https://notgithub.com/example-owner/app.git",     # the host only ends in github.com
    "https://github.com.example.org/example-owner/app",  # the host only starts with it
    "github.com.example.org:example-owner/app.git",
    "git@gitlab.com:example-owner/app.git",
    "https://github.com/example-owner/app/pull/3",     # a page inside a repository, not a remote
    "https://github.com/example-owner",                # an owner alone
    "https://github.com/example-owner/.git",           # no name before .git
    "https://github.com/example-owner/..",
    "/srv/git/example-owner/app.git",                  # a local path
    "file:///github.com/example-owner/app.git",
    "ftp://github.com/example-owner/app.git",          # not a scheme git uses for a remote
    "example-owner/app",                               # an owner/name is not an address
    "",
    None,
]


@pytest.mark.parametrize("address,expected", FORMS)
def test_slug_reads_every_form_of_an_address(address, expected):
    assert gr.slug(address) == expected


@pytest.mark.parametrize("address", NEAR_MISSES)
def test_slug_reads_nothing_from_an_address_that_only_looks_like_one(address):
    assert gr.slug(address) is None


def test_slug_reads_another_host_when_asked():
    assert gr.slug("git@git.example.org:team/tool.git", host="git.example.org") == "team/tool"
    assert gr.slug("git@github.com:team/tool.git", host="git.example.org") is None


def test_shown_leaves_out_a_user_and_password():
    assert gr.shown("https://user:secret@example.org/a/b.git") == "https://example.org/a/b.git"
    assert gr.shown("https://token@example.org") == "https://example.org"
    assert gr.shown("git@example.org:a/b.git") == "git@example.org:a/b.git"


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True)


def clone(tmp_path, name, origin=None):
    folder = tmp_path / name
    folder.mkdir()
    git(folder, "init", "-q")
    if origin:
        git(folder, "remote", "add", "origin", origin)
    return folder


def test_read_names_the_repository_of_the_folders_origin(tmp_path):
    folder = clone(tmp_path, "app", "git@github.com:Example-Owner/App.git")
    assert gr.read(str(folder)) == ("Example-Owner/App", "")
    assert gr.of_folder(str(folder)) == "Example-Owner/App"
    (folder / "sub").mkdir()
    assert gr.of_folder(str(folder / "sub")) == "Example-Owner/App"


def test_read_reads_another_remote_by_name(tmp_path):
    folder = clone(tmp_path, "app", "git@github.com:example-owner/fork.git")
    git(folder, "remote", "add", "upstream", "https://github.com/example-owner/app.git")
    assert gr.of_folder(str(folder), "upstream") == "example-owner/app"


def test_read_says_why_it_found_none(tmp_path):
    none = clone(tmp_path, "none")
    found, why = gr.read(str(none))
    assert found is None and "remote origin" in why and str(none) in why
    loose = tmp_path / "loose"
    loose.mkdir()
    found, why = gr.read(str(loose))
    assert found is None and "git could not read" in why
    elsewhere = clone(tmp_path, "elsewhere", "https://user:secret@gitlab.example.org/team/app.git")
    found, why = gr.read(str(elsewhere))
    assert found is None and "names no repository on github.com" in why
    assert "secret" not in why and "user:" not in why and "https://gitlab.example.org/team/app.git" in why


def test_read_passes_the_environment_and_the_limit_to_git():
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        return subprocess.CompletedProcess(argv, 0, stdout="git@github.com:o/r.git\n", stderr="")

    assert gr.read("/x", env={"PATH": "/bin"}, run=run, timeout_s=3) == ("o/r", "")
    assert seen["argv"] == ["git", "-C", "/x", "remote", "get-url", "origin"]
    assert seen["env"] == {"PATH": "/bin"} and seen["timeout"] == 3


def test_read_turns_a_git_that_cannot_run_into_a_reason():
    def run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 3)

    found, why = gr.read("/x", run=run)
    assert found is None and "git could not read the remote origin of /x" in why


#: links in free text, and the repositories they name, in order and each once
TEXTS = [
    ("see https://github.com/example-owner/app for it", ["example-owner/app"]),
    ("github.com/example-owner/app/pull/3 and www.github.com/other/tool/issues", ["example-owner/app", "other/tool"]),
    ("clone http://github.com/example-owner/app.git.", ["example-owner/app"]),
    ("Built on github.com/example-owner/app.v2.", ["example-owner/app.v2"]),
    ("(https://github.com/Example-Owner/Mixed_Case) then github.com/example-owner/mixed_case",
     ["Example-Owner/Mixed_Case"]),
    ("one https://github.com/a-b/c?tab=readme-ov-file#install two", ["a-b/c"]),
    ("https://x-access-token@github.com/example-owner/app", ["example-owner/app"]),
]

#: text that mentions GitHub and names no repository: each must read as an empty list
NO_REPO = [
    "https://notgithub.com/example-owner/app",
    "https://gist.github.com/example-owner/0123abcd",
    "https://api.github.com/repos/example-owner/app",
    "https://github.com/example-owner",
    "https://github.com/orgs/example-org/people",
    "https://github.com/settings/keys",
    "https://github.com/example-owner/...",
    "https://gitlab.com/example-owner/app",
    "example-owner/app on GitHub",
    "",
    None,
]


@pytest.mark.parametrize("text,want", TEXTS)
def test_named_in_reads_every_link(text, want):
    assert gr.named_in(text) == want


@pytest.mark.parametrize("text", NO_REPO)
def test_named_in_reads_no_repository_where_there_is_none(text):
    assert gr.named_in(text) == []
