# One file for each change

A change to the package adds one file here, named after what it does, for example `+retry-on-timeout.change.md`. The `+` and the `.change.md` are fixed, the words between them are yours. The file holds the line a user of the package reads in CHANGELOG.md, without the leading dash.

So two open pull requests never write the same line of one file. CHANGELOG.md itself is written only when a version is released, by `towncrier build`, which gathers these files and deletes them. CONTRIBUTING.md has the steps.
