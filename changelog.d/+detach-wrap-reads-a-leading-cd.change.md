`claude-ops detach` lines that start with one `cd <folder> &&` are started through the wrapper too, with that folder as the job's folder unless the line gives `--cwd`.
