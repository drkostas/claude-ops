- The quoted-globs hook also reads a program behind one that only starts it (`timeout 60 grep`, `rtk bypass grep`,
  `xargs grep`, `bash -c "grep ..."`). A quoted pattern that begins like another one (`'--include=*.ts'` beside
  `'--include=*.tsx'`) is no longer refused. Every hook that reads past a starting program now
  also reads past `/usr/bin/time` and `doas`.
