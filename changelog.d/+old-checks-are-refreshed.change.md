- `claude-ops merge` no longer merges on old checks when the base has moved. A pull request whose checks began more than
  two hours ago (`--refresh-checks-after`), and whose base has gained commits since, is brought up to date once and
  merged on new checks. Otherwise the last line says how old the checks were and what the base gained.
