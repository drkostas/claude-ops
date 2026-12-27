Two jobs that `claude-ops detach` starts within one second without `--log` get a log each. Until now they shared one, so a wait for the end line of the longer job could end with the shorter one.
