# checkmill

Run CI checks in parallel, with a log, a result and a time limit for each.

Two small tools for a CI job (GitHub Actions or any other) and for your own shell:

- `checkmill parallel` runs the checks listed in a file side by side. One failing check does not cut the others short.
- `checkmill timeout` runs one command under a time limit, on hosts that have no `timeout(1)` too.

Linux and macOS. Python 3.9 or later and bash 3.2 or later; nothing to install beyond that. `CHECKMILL_PYTHON` names
another Python than the `python3` on `PATH`.

## Status

Version 0.1.0 is what this README describes. Planned for later versions, none of it here yet:

- batching reviewed PRs into one CI run;
- a check that the code your other checks quote is still there;
- pruning old artifacts and caches on self-hosted runners.

## Install

Clone the repository at a tag or a commit and call `bin/checkmill`, or put `bin/` on `PATH`. In CI, pin the commit:

```yaml
- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
  with:
    repository: mgh3326/checkmill
    ref: <commit SHA>
    path: .checkmill
- run: .checkmill/bin/checkmill parallel --checks ci/checks.json --out "$RUNNER_TEMP/checks"
```

## checkmill parallel

```sh
checkmill parallel --checks examples/checks.json --out out
checkmill parallel --checks examples/checks.json --dry-run
```

The checks file ([example](examples/checks.json)):

```json
{
  "schema": "checkmill-parallel-v1",
  "cwd": "..",
  "deadline_s": 600,
  "checks": [
    {"name": "lint", "command": ["make", "lint"]},
    {"name": "unit-tests", "command": ["make", "test"], "env": {"EXAMPLE_MODE": "fast"}}
  ]
}
```

| key | meaning |
|---|---|
| `checks[].name` | letters, digits, `.`, `-`, `_`, not starting with punctuation; unique ignoring case; names the log and the result file |
| `checks[].command` | the program and its arguments; no shell unless you name one |
| `checks[].env` | extra environment variables for that check |
| `cwd` | folder the checks run in, relative to the checks file; without it, the folder you call from |
| `deadline_s` | time limit of the run, default 1320; `--deadline` wins |

What you get:

- `<out>/logs/<name>.log`: everything the check wrote, stdout and stderr together.
- `<out>/results/step-<name>.json`: state (`passed`, `failed`, `timed-out`, `cancelled`), exit status, start, end, seconds.
- `<out>/results/summary.json`: one record of the whole run, written last. An earlier summary in the same folder is
  removed before the checks start, so a run that is killed leaves none. Every record carries the run's `run_id`.
- On stdout: each check's log as one group when it ends (`::group::`, and `::error` for a check that did not pass, which
  GitHub Actions folds and annotates), then a table of all checks.

`--log-dir` and `--result-dir` move the two folders. Without `--out`, a new temporary folder is used and named on the
first line.

Each check starts in its own process group. At the deadline, or on SIGINT or SIGTERM, what still runs gets SIGTERM and
then SIGKILL, its log so far is printed, and the run fails. A check that needs a shorter limit of its own wraps its
command in `checkmill timeout`. A check that exits and leaves a background process behind is not tracked further.

Exit status: 0 when every check passed, 1 when one did not, 128 + N when signal N stopped the run, 2 for a bad checks
file or bad options.

## checkmill timeout

```sh
checkmill timeout <seconds> <kill-after-seconds> -- <command> [args...]
checkmill timeout 600 30 -- make test
```

After `<seconds>` the command's process group gets SIGTERM, and `<kill-after-seconds>` later SIGKILL. `0` seconds means
no limit. `--dry-run`, before the seconds, prints what would run.

Exit status: the command's own; 124 once the limit fired (also when SIGKILL was needed, where GNU `timeout` says 137);
130 or 143 when `checkmill timeout` itself was interrupted or terminated, after it has passed the signal on; 64 for a
usage error.

## Development

```sh
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
