- The no-session-links hook refuses to send GitHub a body, notes or input file that cannot be read before the command
  runs, for example one that a program makes earlier in the same call. Its text went out without a check. It also reads
  what a `curl` to GitHub's API sends, finds the file behind a pattern such as `notes/a*.md`, and reports a sessions
  folder it cannot list instead of taking it for an empty one.
