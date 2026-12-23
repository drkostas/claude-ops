#!/bin/bash
# changelog_files.sh <base>   a pull request against <base> says what it changes in a file of its own in changelog.d
# changelog_files.sh --tag    the commit a version is released from has gathered every one of them into CHANGELOG.md
#
# Every pull request used to write its line at the top of CHANGELOG.md, so of two open ones the second to merge always
# conflicted. Git alone answers both questions, so this installs nothing. Exit 1 with what to do when the answer is no.
set -u
cd "$(git rev-parse --show-toplevel)" || exit 2
waiting() { git ls-files 'changelog.d/*.change.md'; }
entries() { git show "$1:CHANGELOG.md" 2>/dev/null | grep -c '^- '; }
version() { git show "$1:pyproject.toml" 2>/dev/null | sed -n 's/^version = //p' | head -1; }
no() { printf '%s\n' "$@" >&2; exit 1; }
gathered() {
  [ -z "$(waiting)" ] || no "These files are not in CHANGELOG.md yet:" "$(waiting)" \
    "Run towncrier build --yes --version <the new version> in the release pull request."
  ! grep -q '^## Unreleased' CHANGELOG.md || no "CHANGELOG.md still has an Unreleased heading. Its lines belong to this version, so remove the heading."
}

if [ "${1:-}" = --tag ]; then gathered; echo "every change is in CHANGELOG.md"; exit 0; fi
base=$(git merge-base "${1:?changelog_files.sh <base> | --tag}" HEAD) || no "git finds no common commit with $1, so nothing was checked"
changed=$(git diff --name-only "$base" HEAD) || exit 2
if [ "$(version "$base")" != "$(version HEAD)" ]; then gathered; echo "a release, and every change is in CHANGELOG.md"; exit 0; fi
# an older line may be corrected there, so what counts is a line more than the base has
[ "$(entries HEAD)" -le "$(entries "$base")" ] || no "Please write this line in a file of its own, for example changelog.d/+a-few-words.change.md." \
  "CHANGELOG.md is written only when a version is released (changelog.d/README.md)."
odd=$(git ls-files changelog.d | grep -vE '^changelog\.d/(README\.md|_template\.md|\+[A-Za-z0-9._-]+\.change\.md)$')
[ -z "$odd" ] || no "This name is not one the release reads:" "$odd" "Please name it changelog.d/+a-few-words.change.md."
if grep -q '^src/' <<< "$changed" && [ -z "$(git diff --name-only --diff-filter=AM "$base" HEAD -- 'changelog.d/*.change.md')" ]; then
  no "This changes the package and does not say what a user gets." "Please add changelog.d/+a-few-words.change.md with that line (changelog.d/README.md)."
fi
echo "the changelog has what it needs"
