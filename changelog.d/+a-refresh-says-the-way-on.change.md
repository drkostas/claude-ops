- When `claude-ops merge` cannot refresh old checks, its refusal names the way on (`--refresh-checks-after` with a longer
  time). One failed read of the base's commits is tried again before it ends the wait.
