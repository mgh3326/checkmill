#!/usr/bin/env bash
# checkmill timeout [--dry-run] <seconds> <kill-after-seconds> -- <command> [args...]
#
# Portable stand-in for 'timeout --kill-after=<k>s <s>s <command>' on hosts
# without coreutils (a stock macOS has neither GNU timeout nor gtimeout).
# Job control is switched on so the command AND the watchdog each run in their
# own process group: on expiry the watchdog kills exactly the group this
# invocation started — never the caller's group or unrelated pids — and killing
# the watchdog itself takes its group (its in-flight sleep) with it.
# Exit status: the command's own status, 124 once the timeout fired (GNU
# timeout's default), or 128+SIG when this script itself was signalled
# (the signal is forwarded to the child group first, with the same KILL
# escalation after the grace period). Zero <seconds> means no timeout.
set -uo pipefail
set +x

usage_line='usage: checkmill timeout [--dry-run] <seconds> <kill-after-seconds> -- <command> [args...]'

fail() { printf '%s\n' "$1" >&2; exit 64; }

# Stop a helper (a job in its own process group) and everything in that group. When the command ends at once, the helper
# is still starting its sleep, and a surviving sleep holds the command's output open until it ends. Hence:
#   * SIGKILL: a process that has not yet reset bash's signal handlers swallows a SIGTERM (seen on Linux and macOS);
#   * twice: on a loaded macOS host one group kill still misses it (likely a fork in flight). Once the helper is reaped
#     it cannot fork again, so the second kill gets whatever is left.
# The redirect also keeps bash's "Killed" job notice off the command's stderr.
stop_group() {
    {
        kill -KILL -- "-$1"
        wait "$1"
        kill -KILL -- "-$1"
    } 2>/dev/null
}

show_help() {
    cat <<USAGE
$usage_line

Run a command under a time limit. After <seconds> the command's process group gets SIGTERM, and
<kill-after-seconds> later SIGKILL. 0 for <seconds> means no limit.

  --dry-run   print what would run and under which limits; start nothing
  --help      this text

Exit status: the command's own; 124 once the time limit fired (also when SIGKILL was needed);
130 or 143 when checkmill timeout itself got SIGINT or SIGTERM; 64 for a usage error.
USAGE
}

dry_run=''
while [[ $# -gt 0 ]]; do
    case "$1" in
        --help | -h) show_help; exit 0 ;;
        --dry-run) dry_run=1; shift ;;
        *) break ;;
    esac
done

[[ $# -ge 4 ]] || fail "$usage_line"
seconds="$1"; kill_after="$2"
[[ "$seconds" =~ ^[0-9]+$ && "$kill_after" =~ ^[0-9]+$ ]] || fail 'seconds values must be non-negative integers'
[[ "$3" == '--' ]] || fail "$usage_line"
shift 3
[[ $# -ge 1 ]] || fail 'missing command after --'

if [[ -n "$dry_run" ]]; then
    if [[ "$seconds" =~ ^0+$ ]]; then
        printf 'DRY-RUN no time limit:'
    else
        printf 'DRY-RUN SIGTERM after %ss, SIGKILL %ss later:' "$seconds" "$kill_after"
    fi
    printf ' %q' "$@"
    printf '\n'
    exit 0
fi

if [[ "$seconds" =~ ^0+$ ]]; then
    "$@"
    exit $?
fi

# The "it fired" mark lives in a directory only this invocation can write to.
fired_dir="$(mktemp -d "${TMPDIR:-/tmp}/checkmill-timeout.XXXXXX")" || exit 69
fired_flag="$fired_dir/fired"
trap 'rm -rf -- "$fired_dir"' EXIT

forwarded=''
trap 'forwarded=INT' INT
trap 'forwarded=TERM' TERM

set -m
"$@" &
child=$!
(
    sleep "$seconds"
    if kill -0 "$child" 2>/dev/null; then
        : >"$fired_flag"
        if kill -TERM -- "-$child" 2>/dev/null; then
            sleep "$kill_after"
            kill -KILL -- "-$child" 2>/dev/null
        fi
    fi
) &
watcher=$!

set +e
wait "$child"
rc=$?

if [[ -n "$forwarded" ]]; then
    # The signal hit us (runner cancel / Ctrl-C), not the child: forward it to
    # the child's group, then wait for the child, escalating to KILL after the
    # grace just like GNU timeout applies --kill-after to a forwarded signal.
    # The escalation timer must spawn BEFORE we ignore INT/TERM: a subshell
    # created under trap '' inherits SIG_IGN and could not be TERM-killed,
    # stalling this path for the whole grace. Afterwards we ignore further
    # INT/TERM so a second signal cannot interrupt the wait and leave the
    # child group un-killed.
    kill -"$forwarded" -- "-$child" 2>/dev/null
    (
        sleep "$kill_after"
        kill -KILL -- "-$child" 2>/dev/null
    ) &
    esc=$!
    trap '' INT TERM
    wait "$child" 2>/dev/null
    stop_group "$esc"
    stop_group "$watcher"
    if [[ "$forwarded" == INT ]]; then exit 130; else exit 143; fi
fi

# Kill the watcher's whole group: the plain form would orphan its in-flight
# sleep (a child of the watcher subshell) holding our stdout/stderr open for up
# to <seconds> after the command finished.
stop_group "$watcher"
set +m

if [[ -f "$fired_flag" ]]; then
    exit 124
fi
exit "$rc"
