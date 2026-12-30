# Changelog

## 0.1.1 (2026-12-30)

- An old file that the agent only touched, copied or renamed counted as proof of work, so an answer such as "I could not reach the server" passed with a note. Contents are now compared with the state before the run. A file with old contents proves nothing: such an answer fails, and without one the run is good with a note, because the same result may have been written again.
- `unchanged` did not look behind symbolic links: a change to a linked file, or inside a linked folder named there, was not seen.
- A job named `_log` waited 30 seconds for its own lock.

## 0.1.0 (2026-12-30)

First release: `run`, `check`, `status`, `new` and `entry`. Conditions on files, commands, wording and unchanged paths, a lock, limits on time, cost and output, repeats for network failures and usage limits, missed and overdue runs, a notice on failure and recovery.
