# Changelog

## 0.1.0 - 2026-12-26

First version.

- `checkmill parallel`: run the checks listed in a file side by side, with a log and a result for each, one summary, a
  deadline for the run.
- `checkmill timeout`: run one command under a time limit. A command that ends at once does not leave the watchdog's
  `sleep` holding the output.
