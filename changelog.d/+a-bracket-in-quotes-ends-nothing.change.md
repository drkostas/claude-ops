`wide_kill` reads a command such as `X=$(sed 's/a)b//' f); killall node` again. A bracket in quotes inside `$(...)` or `<(...)` was taken for its end, and the call went on unjudged.
