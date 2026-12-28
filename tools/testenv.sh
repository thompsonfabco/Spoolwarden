#!/usr/bin/env bash
# The one test recipe: a builder, a reviewer, the merge gate and CI all run this, so "green" means the same at each stage.
#
#   bash tools/testenv.sh [--root] [--klipper] [--lint] [--no-retry] [--only server,pc-sync,other,get] [--workers N] [--shard I/N|audit|audit:I/N [--list]] [-- PYTEST-ARGS]
#
# Default: the server suite and pc-sync in parallel, then printer-pack + orca-spool-sync + the reader's tools, the design tokens and the get.sh end
# to end. --root adds the tests that need root (sudo without a password), --klipper the Klipper end to end (tools/e2e/klipper.sh),
# --lint shellcheck. The printer-pack, orca-spool-sync, reader and tests/ run ("other") is on SPOOLWARDEN_TESTENV_OTHER_WORKERS workers
# (default 8, worksteal) with no second try alone, so what fails there in the crowd fails the suite. PYTEST-ARGS go to the server suite (for example --durations=30). Every suite runs even after a failure, and
# the last lines are each suite's counts and wall time; the exit code is non-zero if any of them failed.
#
# Timing: every pytest run passes --durations=60 first, so its 60 slowest test phases are listed (a --durations in PYTEST-ARGS
# comes later and wins), and writes a junit XML (<run>.xml; a second try alone is <run>-again.xml) to SPOOLWARDEN_TESTENV_RESULTS, by
# default results/ in the run folder under ~/.cache/filament-kit, which is kept when the rest of the run folder goes; the
# summary's last line names it, and run folders older than 7 days are removed at the next start. Each run prints its clock time
# at start and at end.
#
# CI splits the server suite into parallel jobs, because on a 4-core runner the whole of it outlasts any sensible time limit:
# --shard I/N runs the not-browser_audit tests of shard I of N (1-based), a fixed split of the test files (tools/testenv_plugin/
# sw_shard.py; a file too long for one shard is divided by test id, listed as name#J/K), and --shard audit runs the browser_audit tests alone (every test of a browser lane file in sw_lanes.py carries the
# mark, so the non-browser runs never start a browser). Both run the server suite only. Every file is in exactly one
# shard and the audit group takes the marked tests of all of them, so the shards and the audit group together are the whole
# suite (server/tests/test_testenv_shards.py proves that, and that the workflow runs every shard). --list prints a shard's files
# and exits. No --shard: everything, as above.
#
# The server suite is two runs: everything but the tests marked browser_audit (Node + headless Chrome, test_*audit*.py) on
# --workers N, then those alone on 2 workers: more browsers at once time out starting DevTools. Where Node or a browser is missing
# they skip. The one command: bash tools/testenv.sh --only server.
#
# A test that fails in the crowd of a parallel run gets one more try alone, right after. Each one that passes alone is named as
# FLAKY: a timing race in a test, or a real one in the code, so it's to be read, not ignored. The suite counts as passed only if
# all of them did, and only if the first run reached every test: one that stopped early (xdist's limit on crashed workers, for
# one) fails, with no second try. --no-retry turns the second try off.
#
# Linux or WSL, from a tree on a Linux file system: on /mnt/c every test's file work goes through the Windows bridge. It reuses a
# venv in ~/.cache/filament-kit while server/pyproject.toml, pc-sync/pyproject.toml and the interpreter (its version, resolved
# path and base prefix) stay the same, and the program under test is always this tree's (PYTHONPATH), never the copy in that
# venv, so clones can share one.
#
# Enterprise PostgreSQL tests require PostgreSQL 16-18 binaries (initdb, pg_ctl, psql) in /usr/lib/postgresql/16..18/bin,
# PATH, or SPOOLWARDEN_PG_BIN (the old FK_PG_BIN works too). On Ubuntu/Debian, write create_main_cluster = false to
# /etc/postgresql-common/createcluster.d/50-spoolwarden.conf before installing:
#   postgresql-common postgresql-16 postgresql-client-16 libpq5
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
ONLY=server,pc-sync,other,get
WITH_ROOT=0
WITH_KLIPPER=0
WITH_LINT=0
RETRY=1
WORKERS=${SPOOLWARDEN_TESTENV_WORKERS:-auto}
OTHER_WORKERS=${SPOOLWARDEN_TESTENV_OTHER_WORKERS:-8}
SUITE_TIMEOUT=${SPOOLWARDEN_SUITE_TIMEOUT:-1500}
EXTRA=()
SHARD=
LIST=0
usage() { echo "usage: bash tools/testenv.sh [--root] [--klipper] [--lint] [--no-retry] [--only server,pc-sync,other,get] [--workers N] [--shard I/N|audit|audit:I/N [--list]] [-- PYTEST-ARGS]" >&2; exit 2; }
while [ $# -gt 0 ]; do
    case "$1" in
        --root) WITH_ROOT=1; shift ;;
        --klipper) WITH_KLIPPER=1; shift ;;
        --lint) WITH_LINT=1; shift ;;
        --no-retry) RETRY=0; shift ;;
        --only)
            if [ $# -lt 2 ] || [ -z "$2" ]; then usage; fi
            IFS=, read -ra suites <<< "$2"      # on commas only, as wanted() matches: "server pc-sync" is one unknown name
            named=0
            for suite in "${suites[@]}"; do
                case "$suite" in
                    server|pc-sync|other|get) named=1 ;;
                    "") ;;                      # "server," is still the server
                    *) echo "error: --only knows server, pc-sync, other and get, separated by commas, not '$suite'" >&2; exit 2 ;;
                esac
            done
            [ "$named" -eq 1 ] || usage
            ONLY=$2; shift 2 ;;
        --workers) [ $# -ge 2 ] || usage; WORKERS=$2; shift 2 ;;
        --shard)
            [ $# -ge 2 ] || usage
            case "$2" in
                audit) ;;
                audit:*) [[ "${2#audit:}" =~ ^[1-9][0-9]*/[1-9][0-9]*$ ]] || usage ;;
                [1-9]*/[1-9]*) [[ "$2" =~ ^[0-9]+/[0-9]+$ ]] && [ "${2%/*}" -le "${2#*/}" ] || { echo "error: --shard I/N wants 1 <= I <= N, not '$2'" >&2; exit 2; } ;;
                *) echo "error: --shard wants I/N (for example 2/4) or audit, not '$2'" >&2; exit 2 ;;
            esac
            SHARD=$2; shift 2 ;;
        --list) LIST=1; shift ;;
        --) shift; EXTRA=("$@"); break ;;
        *) usage ;;
    esac
done
[ -z "$SHARD" ] || [ "$ONLY" = server,pc-sync,other,get ] || { echo "error: --shard runs the server suite only; leave --only out" >&2; exit 2; }
[ "$LIST" -eq 0 ] || [ -n "$SHARD" ] || { echo "error: --list goes with --shard" >&2; exit 2; }
[ -z "$SHARD" ] || ONLY=server
wanted() { case ",$ONLY," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }

case "$ROOT" in
    /mnt/*)
        echo "error: $ROOT is on a Windows drive, where the suites crawl. Use a clone on the Linux side:" >&2
        echo "  git clone -b <branch> \"$ROOT\" ~/fk-test && bash ~/fk-test/tools/testenv.sh" >&2
        exit 2 ;;
esac
command -v python3 >/dev/null || { echo "error: python3 is missing" >&2; exit 2; }
SHARD_FILES=()
if [ -n "$SHARD" ] && [ "$SHARD" != audit ]; then
    part=${SHARD#audit:}
    mode=()
    [[ "$SHARD" != audit:* ]] || mode=(audit)
    out=$(python3 "$ROOT/tools/testenv_plugin/sw_shard.py" "${part%/*}" "${part#*/}" "$ROOT/server/tests" "${mode[@]}") || exit 2
    [ -n "$out" ] && mapfile -t SHARD_FILES <<< "$out" || SHARD_FILES=()
    [ "${#SHARD_FILES[@]}" -gt 0 ] && [ -n "${SHARD_FILES[0]}" ] || { echo "error: shard $SHARD has no test file" >&2; exit 2; }
    SHARD_FILES=("${SHARD_FILES[@]/#/tests/}")      # pytest runs in server/
fi
if [ "$LIST" -eq 1 ]; then
    if [ "$SHARD" = audit ]; then echo "audit: every test marked browser_audit, in all of server/tests"; else printf '%s
' "${SHARD_FILES[@]}"; fi
    exit 0
fi

# Self-hosted CI can place both its dependency cache and its run folders on the test volume.
CACHE=${SPOOLWARDEN_TESTENV_CACHE:-$HOME/.cache/filament-kit}
# The harness's settings were renamed; a runner or runbook that still sets an old name would get the defaults silently.
OLD_PREFIX=FK                               # the prefix the harness settings had before the rename
while IFS= read -r name; do
    case $name in
        "${OLD_PREFIX}_TESTENV_"* | "${OLD_PREFIX}_TEST_RAMDIR" | "${OLD_PREFIX}_TEST_VENV" | "${OLD_PREFIX}_SUITE_TIMEOUT" |         "${OLD_PREFIX}_PG_CLONE_"* | "${OLD_PREFIX}_E2E_"*)
            echo "warning: $name is an old name and is ignored; set SPOOLWARDEN_${name#"${OLD_PREFIX}"_} instead" >&2 ;;
    esac
done < <(compgen -e)
(umask 077 && mkdir -p "$CACHE") || exit 2

# Only expire the recipe's own old run folders, as before. A lease protects
# current runs even if the job is delayed or its timestamp is misleading.
# Venvs unused for VENV_KEEP_DAYS go further down; never pip, runner workspaces, PostgreSQL data or other caches.
while IFS= read -r -d '' stale; do
    [[ "$(basename "$stale")" =~ ^run\.[A-Za-z0-9]{6}$ ]] || continue
    [ -O "$stale" ] && [ ! -L "$stale" ] || continue
    if [ -e "$stale/.lease" ]; then
        [ -f "$stale/.lease" ] && [ ! -L "$stale/.lease" ] || continue
        (
            flock -n 8 || exit 0
            rm -rf -- "$stale"
        ) 8<"$stale/.lease"
    else
        # Legacy runs have no lease; retain incomplete directories for diagnosis.
        # Completed legacy runs contain results only.
        if [ -d "$stale/results" ] &&
           [ -z "$(find "$stale" -mindepth 1 -maxdepth 1 ! -name results -print -quit)" ]; then
            rm -rf -- "$stale"
        fi
    fi
done < <(find "$CACHE" -mindepth 1 -maxdepth 1 -type d -name 'run.*' -mtime +7 -print0)

# A killed run's PostgreSQL servers keep running: stop them and remove their folders, before the folders around them go.
if [ -f "$ROOT/tools/testenv_plugin/sw_leftovers.py" ]; then python3 "$ROOT/tools/testenv_plugin/sw_leftovers.py" || true; fi

# A run killed outright (SIGKILL, a lost runner) skips its trap and leaves its sw-run.* TMPDIR behind. Remove those that
# are a day old or more and whose lease no live run holds; a run holds its own from start to end. The age alone proves
# nothing (a run with a moved clock sees every folder as old): one without a lease stays, and is named once below.
no_lease=0                                  # old sw-run.* folders without a lease: kept
STALE_TMP_DAYS=1                            # a sw-run.* folder older than this, with its lease free, is a dead run's
while IFS= read -r -d '' stale; do
    [[ "$(basename "$stale")" =~ ^sw-run\.[A-Za-z0-9]{6}$ ]] || continue
    [ -O "$stale" ] && [ ! -L "$stale" ] || continue
    if [ -e "$stale/.lease" ]; then
        [ -f "$stale/.lease" ] && [ ! -L "$stale/.lease" ] || continue
        (
            flock -n 7 || exit 0
            rm -rf -- "$stale"
        ) 7<"$stale/.lease"
    else
        no_lease=$((no_lease + 1))
    fi
done < <(find "$(python3 -c 'import tempfile; print(tempfile.gettempdir())')" -mindepth 1 -maxdepth 1 -type d -name 'sw-run.*' -mtime +$((STALE_TMP_DAYS - 1)) -print0 2>/dev/null)
[ "$no_lease" -eq 0 ] || echo "note: kept $no_lease old sw-run.* folder(s) without a lease in the temp folder: nothing shows whether a run still uses them" >&2

# The same for test_w01_pool_busy's folder (large files, about 1.5 GB each), which lies on the disk and stays when its
# test is killed. The test holds the folder's lease for as long as it uses it; a folder without one stays.
disk=${SPOOLWARDEN_TEST_DISK:-$(python3 "$ROOT/tools/testenv_plugin/sw_disk.py")}
while IFS= read -r -d '' stale; do
    [[ "$(basename "$stale")" =~ ^sw-poolbusy-[a-z0-9_]{8}$ ]] || continue
    [ -O "$stale" ] && [ ! -L "$stale" ] && [ -f "$stale/.lease" ] && [ ! -L "$stale/.lease" ] || continue
    (
        flock -n 7 || exit 0
        rm -rf -- "$stale" || echo "note: could not remove all of $stale" >&2
    ) 7<"$stale/.lease"
done < <(find "$disk" -mindepth 1 -maxdepth 1 -type d -name 'sw-poolbusy-*' -mtime +$((STALE_TMP_DAYS - 1)) -print0 2>/dev/null)

# RAM-backed run directories hold scratch only; result files live in CACHE.
# Reclaim scratch left by cancelled runs without touching jobs that still hold a lease.
if [ -n "${SPOOLWARDEN_TEST_RAMDIR:-}" ] && [ -d "$SPOOLWARDEN_TEST_RAMDIR" ]; then
    while IFS= read -r -d '' stale; do
        [[ "$(basename "$stale")" =~ ^run\.[A-Za-z0-9]{6}$ ]] || continue
        [ -O "$stale" ] && [ ! -L "$stale" ] || continue
        [ -f "$stale/.lease" ] && [ ! -L "$stale/.lease" ] || continue
        (
            flock -n 7 || exit 0
            rm -rf -- "$stale"
        ) 7<"$stale/.lease"
    done < <(find "$SPOOLWARDEN_TEST_RAMDIR" -mindepth 1 -maxdepth 1 -type d -name 'run.*' -mmin +120 -print0)
fi

# An explicit reserve on CI prevents misleading pytest errors on a full
# filesystem. Also check inodes: ENOSPC can mean either resource is exhausted.
# The guard is advisory, not a reservation against concurrent jobs.
disk_guard() {
    python3 - "$@" <<'PY'
import os
import sys

try:
    reserve = int(os.environ.get("SPOOLWARDEN_TESTENV_MIN_FREE_MIB", "0"))
    inodes = int(os.environ.get("SPOOLWARDEN_TESTENV_MIN_FREE_INODES", "0"))
    if reserve < 0 or inodes < 0:
        raise ValueError("negative disk reserve")
except ValueError as exc:
    print(f"error: invalid test storage reserve: {exc}", file=sys.stderr)
    sys.exit(2)
bad = False
for path in dict.fromkeys(sys.argv[1:]):
    try:
        st = os.statvfs(path)
        mib = st.f_bavail * st.f_frsize // (1024 * 1024)
        free_inodes = st.f_favail
        if mib < reserve or (st.f_files and free_inodes < inodes):
            print(f"error: insufficient test storage at {path}: {mib} MiB, "
                  f"{free_inodes} inodes available; need {reserve} MiB, {inodes} inodes",
                  file=sys.stderr)
            bad = True
    except OSError as exc:
        print(f"error: cannot check test storage at {path}: {exc}", file=sys.stderr)
        bad = True
sys.exit(2 if bad else 0)
PY
}
disk_guard "$CACHE" || exit 2
# The key holds the interpreter itself (resolved path and base prefix), not only its version: a venv built by another
# python3 of the same version (CI's, or one only reachable on another login) can lack the libpython this one needs.
key=$( { cat "$ROOT/server/pyproject.toml" "$ROOT/server/spoolwarden/enterprise-requirements.txt" "$ROOT/pc-sync/pyproject.toml" \
             "$ROOT/printer-pack/tests/requirements.txt"
         python3 -c 'import os, sys; print(sys.version); print(os.path.realpath(sys.executable)); print(sys.base_prefix)'
       } | sha256sum | cut -c1-16)
VENV_KEEP_DAYS=4                            # a cached venv no run has used for this long is removed
VENV=${SPOOLWARDEN_TEST_VENV:-$CACHE/venv-$key}   # SPOOLWARDEN_TEST_VENV: the recipe's own tests, which have one already
export PIP_CACHE_DIR=$CACHE/pip
(
    flock 9                                 # two runs at once: one builds, the other waits and reuses it
    # Each interpreter has a venv of its own; drop the recipe's venvs no run has used for VENV_KEEP_DAYS. A venv in use is
    # never dropped, however old its stamp: every user (this recipe, tools on the test boxes that run from this cache)
    # touches its .used and holds a shared lock on its .done for as long as it runs, and a process running its python
    # also keeps it.
    while IFS= read -r -d '' old; do
        [[ "$(basename "$old")" =~ ^venv-[0-9a-f]{16}$ ]] && [ "$old" != "$VENV" ] && [ -O "$old" ] && [ ! -L "$old" ] || continue
        stamp=$old/.used; [ -e "$stamp" ] || stamp=$old/.done
        [ -n "$(find "$stamp" -maxdepth 0 -mtime +$((VENV_KEEP_DAYS - 1)) 2>/dev/null)" ] || [ ! -e "$stamp" ] || continue
        if pgrep -f -- "$old/bin/" >/dev/null 2>&1; then continue; fi
        if [ -f "$old/.done" ]; then
            (
                flock -n -x 5 || exit 0             # held shared by a run using it: keep it
                echo "==> removing the test venv $old (unused for $VENV_KEEP_DAYS days)"
                rm -rf -- "$old"
            ) 5<"$old/.done"
        else
            echo "==> removing the unfinished test venv $old"
            rm -rf -- "$old"
        fi
    done < <(find "$CACHE" -mindepth 1 -maxdepth 1 -type d -name 'venv-*' -print0)
    if [ ! -f "$VENV/.done" ]; then
        echo "==> building the test venv ($VENV)"
        rm -rf "$VENV"
        # from a copy: pip leaves build/ in what it builds, and server/build on PYTHONPATH would hide the `build` package
        src=$(mktemp -d "$CACHE/src.XXXXXX")
        # the enterprise extra first, from the hashed file `modules apply` installs: the SAML and LDAP tests need it
        cp -r "$ROOT/server" "$ROOT/pc-sync" "$src/" \
            && python3 -m venv "$VENV" \
            && "$VENV/bin/python" -m pip install -q --require-hashes --only-binary :all: \
                -r "$src/server/spoolwarden/enterprise-requirements.txt" \
            && "$VENV/bin/python" -m pip install -q "$src/server[test,web,enterprise]" "$src/pc-sync[test]" \
            && "$VENV/bin/python" -m pip install -q -r "$ROOT/printer-pack/tests/requirements.txt" \
            && touch "$VENV/.done"
        rm -rf "$src"
    fi
    if [ -f "$VENV/.done" ]; then touch "$VENV/.used"; fi
) 9>"$CACHE/venv.lock"
[ -f "$VENV/.done" ] || { echo "error: could not build the test venv" >&2; exit 2; }
exec 6<"$VENV/.done"                        # held shared for the whole run: the venv prune above leaves this venv alone
flock -s 6 || exit 2

# In the home folder: /tmp can be a small tmpfs shared with everything else on the machine.
KEEP=$(mktemp -d "$CACHE/run.XXXXXX") || exit 2
RUN=$KEEP
# Lock is inherited by child processes; a cancelled job's active children
# still protect their run folder from retention cleanup.
exec 8>"$KEEP/.lease" || exit 2
flock -n 8 || exit 2
RUN_TMP=                                    # the run's own TMPDIR when it is not $RUN/temp; removed by cleanup
# shellcheck disable=SC2317,SC2329  # the trap below calls it (SC2317 is what shellcheck before 0.10 says)
cleanup() {
    if [ "$WITH_ROOT" -eq 1 ] && [ "$(id -u)" -ne 0 ]; then sudo -n rm -rf "$RUN/t-root"; fi
    # the junit XML stays; the rest of the run folder goes
    if [ "$RUN" != "$KEEP" ]; then rm -rf "$RUN"; fi
    if [ -n "$RUN_TMP" ]; then rm -rf "$RUN_TMP"; fi
    find "$KEEP" -mindepth 1 -maxdepth 1 ! -name results ! -name .lease -exec rm -rf {} +
    # Keep the lease alongside the retained result files for safe age pruning.
    rmdir "$KEEP/results" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# SPOOLWARDEN_TEST_RAMDIR names a memory file system of the test box's own (a tmpfs mount sized for a run): the run folder, every
# --basetemp, the throwaway PostgreSQL clusters and TMPDIR then live there, and the junit XML stays in the home folder so
# it outlives the run. Unset, or not a writable folder: the home folder, as before.
if [ -n "${SPOOLWARDEN_TEST_RAMDIR:-}" ]; then
    if [ -d "$SPOOLWARDEN_TEST_RAMDIR" ] && [ -w "$SPOOLWARDEN_TEST_RAMDIR" ]; then
        RUN=$(mktemp -d "$SPOOLWARDEN_TEST_RAMDIR/run.XXXXXX") || exit 2
        exec 7>"$RUN/.lease" || exit 2
        flock -n 7 || exit 2
        mkdir -p "$RUN/temp" || exit 2
        export TMPDIR=$RUN/temp
    else
        echo "note: SPOOLWARDEN_TEST_RAMDIR=$SPOOLWARDEN_TEST_RAMDIR is not a writable folder; the run stays in $CACHE" >&2
    fi
fi
# A folder on the disk also in a ramdisk run, emptied by the trap above: for a test whose data is too large for memory.
export SPOOLWARDEN_TEST_DISK=$KEEP
# Every run has a TMPDIR of its own, which the trap above removes: what the tests and the browsers they start leave in the
# temp folder (Chrome's org.chromium.Chromium.* folders, the profile of a killed browser) goes with it. Outside a ramdisk
# run it is a folder in the temp folder the run would use anyway, so storage stays where it was and the path stays short:
# Chrome's SingletonSocket is a Unix socket in it, and a socket path may not pass 107 bytes.
if [ "${TMPDIR:-}" != "$RUN/temp" ]; then
    RUN_TMP=$(mktemp -d -t sw-run.XXXXXX) || exit 2    # -t: in $TMPDIR, else the system temp folder
    exec 7>"$RUN_TMP/.lease" || exit 2      # held for the whole run: the stale-folder prune above leaves it alone
    flock -n 7 || exit 2
    export TMPDIR=$RUN_TMP
fi
RESULTS=${SPOOLWARDEN_TESTENV_RESULTS:-$KEEP/results}
mkdir -p "$RESULTS" || exit 2
disk_guard "$RUN" "$RESULTS" "$(python3 -c 'import tempfile; print(tempfile.gettempdir())')" || exit 2
export PYTHONPATH=$ROOT/server:$ROOT/pc-sync:$ROOT/tools/testenv_plugin
export PYTHONDONTWRITEBYTECODE=1

SUMMARY=()
FAILED=0
# run NAME DIR COMMAND...: stream its output, keep its counts and time
run() {
    local name=$1 dir=$2 start=$SECONDS rc counts
    local -a pipeline_status
    shift 2
    disk_guard "$RUN" "$RESULTS" "$(python3 -c 'import tempfile; print(tempfile.gettempdir())')" || exit 2
    FAILED_BEFORE=$FAILED
    if [ "${SUITE_NAME:-}" != "$name" ]; then SUITE_NAME=$name; SUITE_START=$start; fi
    echo
    echo "==> $name start $(date +%H:%M:%S)"
    (cd "$dir" && timeout "$SUITE_TIMEOUT" "$@") 2>&1 | python3 "$ROOT/tools/testenv_plugin/mirror_log.py" "$RUN/$name.log"
    pipeline_status=("${PIPESTATUS[@]}")
    rc=${pipeline_status[0]}
    if [ "${pipeline_status[1]}" -ne 0 ]; then
        echo "error: could not retain the $name test log; infrastructure failure" >&2
        rc=2
    fi
    echo "==> $name end $(date +%H:%M:%S), exit $rc"
    counts=$(grep -E '[0-9]+ (passed|failed|error|errors|skipped)' "$RUN/$name.log" | tail -n 1 | sed -E 's/^=+ *//; s/ *=+$//; s/ in [0-9.]+s.*$//')
    [ -n "$counts" ] || counts="$(grep -cE '^ok[: ]' "$RUN/$name.log") checks ok"
    [ "$rc" -eq 0 ] || FAILED=1
    [ "$rc" -ne 124 ] || counts="timed out after ${SUITE_TIMEOUT}s"
    LAST_RC=$rc
    LAST_COUNTS=$counts
    SUMMARY+=("$(printf '%-5s %-10s %5ss  %s' "$([ "$rc" -eq 0 ] && echo ok || echo FAIL)" "$name" "$((SECONDS - start))" "$counts")")
}
# has_selector: PYTEST-ARGS narrow what runs (-k, -m, or a test path), so a group left with nothing is the person's doing, not a fault
has_selector() {
    local arg
    for arg in "${EXTRA[@]}"; do
        case "$arg" in -k|-k?*|-m|-m?*|--keyword*|*::*|*.py|tests|tests/*) return 0 ;; esac
    done
    return 1
}
PYTEST=("$VENV/bin/python" -m pytest -q -rfEs -p no:cacheprovider --durations=60)
FLAKY=()

OUTCOMES=("$VENV/bin/python" "$ROOT/tools/testenv_plugin/sw_outcomes.py")

# parallel NAME DIR [PYTEST-ARGS]: run, and what failed once more alone. pytest itself says what failed and what was reached, in a
# file (sw_outcomes), so nothing here depends on how a line of its output happens to read.
parallel() {
    local name=$1 dir=$2 ids passed why kept first out
    local first_out=$RUN/$name.outcomes again_out=$RUN/$name.outcomes-again
    shift 2
    run "$name" "$dir" "${PYTEST[@]}" -p sw_outcomes --sw-outcomes="$first_out" --junitxml="$RESULTS/$name.xml" -n "$WORKERS" --dist=worksteal --basetemp="$RUN/t-$name" "$@"
    case "${LAST_RC:-0}:$RETRY" in 0:*|1:1) ;; *) return 0 ;; esac    # exit 0 must have reached every test as well
    if ! why=$("${OUTCOMES[@]}" complete "$first_out"); then     # what wasn't reached can't pass by what was: no second try
        FAILED=1
        unset 'SUMMARY[-1]'
        SUMMARY+=("$(printf '%-5s %-10s %5ss  %s; %s, no second try' FAIL "$name" "$((SECONDS - SUITE_START))" "$LAST_COUNTS" "$why")")
        return 0
    fi
    [ "${LAST_RC:-0}" -eq 1 ] || return 0
    out=$("${OUTCOMES[@]}" failed "$first_out") || return 0
    [ -n "$out" ] && mapfile -t ids <<< "$out" || ids=()
    [ "${#ids[@]}" -gt 0 ] && [ -n "${ids[0]}" ] || return 0
    first=$FAILED_BEFORE
    FAILED=$first
    unset 'SUMMARY[-1]'
    kept=$LAST_COUNTS
    run "$name" "$dir" "${PYTEST[@]}" -p sw_outcomes --sw-outcomes="$again_out" --junitxml="$RESULTS/$name-again.xml" --basetemp="$RUN/t-$name-again" "${ids[@]}"
    unset 'SUMMARY[-1]'
    out=$("${OUTCOMES[@]}" passed "$again_out") || out=""
    [ -n "$out" ] && mapfile -t passed <<< "$out" || passed=()
    [ "${#passed[@]}" -eq 0 ] || FLAKY+=("${passed[@]}")
    if [ "$LAST_RC" -eq 0 ] && [ "${#passed[@]}" -eq "${#ids[@]}" ]; then
        SUMMARY+=("$(printf '%-5s %-10s %5ss  %s; %s passed only alone' ok "$name" "$((SECONDS - SUITE_START))" "$kept" "${#ids[@]}")")
    else
        FAILED=1        # a test that only skips alone leaves pytest content, and it still never passed
        SUMMARY+=("$(printf '%-5s %-10s %5ss  %s; alone: %s; %s of %s passed' FAIL "$name" "$((SECONDS - SUITE_START))" "$kept" "$LAST_COUNTS" "${#passed[@]}" "${#ids[@]}")")
    fi
}

has_pg_bin() {
    local d ver
    PG_BIN=${SPOOLWARDEN_PG_BIN:-${FK_PG_BIN:-}}    # the new name first, then the old one
    if [ -n "$PG_BIN" ]; then
        [ -x "$PG_BIN/initdb" ] && [ -x "$PG_BIN/pg_ctl" ] && [ -x "$PG_BIN/psql" ]
        return $?
    fi
    for d in /usr/lib/postgresql/1[6-8]/bin; do
        if [ -x "$d/initdb" ] && [ -x "$d/pg_ctl" ] && [ -x "$d/psql" ]; then
            return 0
        fi
    done
    if command -v initdb >/dev/null 2>&1 && command -v pg_ctl >/dev/null 2>&1 && command -v psql >/dev/null 2>&1; then
        ver=$(initdb --version 2>/dev/null || true)
        [[ "$ver" =~ [[:space:]](16|17|18)([.[:space:]]|$|beta|rc|devel) ]] && return 0
    fi
    return 1
}

if wanted server; then
    if ! has_pg_bin; then
        echo "note: PostgreSQL 16-18 binaries (initdb, pg_ctl, psql) not found in /usr/lib/postgresql/16..18/bin, PATH, or SPOOLWARDEN_PG_BIN; Enterprise PostgreSQL tests will fail on Linux (install postgresql-common postgresql-16 postgresql-client-16 libpq5 with create_main_cluster = false)." >&2
    fi
    if [[ "$SHARD" != audit* ]]; then
        files=()                                # what pytest is given: a sliced file once, its slices as options
        slices=()                               # --sw-slice options, for the files this shard holds only a part of
        for entry in "${SHARD_FILES[@]}"; do
            file=${entry%%#*}
            [ "$file" = "$entry" ] || slices+=("--sw-slice=${entry#tests/}")
            [[ " ${files[*]} " = *" $file "* ]] || files+=("$file")
        done
        [ "${#slices[@]}" -eq 0 ] || slices=(-p sw_shard "${slices[@]}")
        parallel server "$ROOT/server" -p sw_pg -m "not browser_audit" "${files[@]}" "${slices[@]}" "${EXTRA[@]}"
    fi
    if { [ -z "$SHARD" ] || [[ "$SHARD" = audit* ]]; } && grep -rqs --include='*.py' browser_audit "$ROOT/server/tests"; then      # a tree without any has nothing to run as a group
        saved=$WORKERS
        WORKERS=${SPOOLWARDEN_TESTENV_AUDIT_WORKERS:-2}
        parallel server-audit "$ROOT/server" -p sw_pg -m browser_audit "${SHARD_FILES[@]}" "${EXTRA[@]}"
        if [ "${LAST_RC:-0}" -eq 5 ] && has_selector; then       # exit 5 = nothing selected: the person's own -k or path asked for that
            FAILED=$FAILED_BEFORE
            unset 'SUMMARY[-1]'
            SUMMARY+=("$(printf '%-5s %-10s %5ss  %s' ok server-audit "$((SECONDS - SUITE_START))" "no audit test matched your selector")")
        fi
        WORKERS=$saved
    fi
fi
if wanted pc-sync; then
    parallel pc-sync "$ROOT/pc-sync"
fi
if wanted other; then
    run other "$ROOT" "${PYTEST[@]}" --junitxml="$RESULTS/other.xml" -n "$OTHER_WORKERS" --dist=worksteal --basetemp="$RUN/t-other" printer-pack/tests integrations/orca-spool-sync/tests reader/tools tests
fi
if wanted get; then
    run get "$ROOT" "$VENV/bin/python" tools/test_get_e2e.py
fi
if [ "$WITH_ROOT" -eq 1 ]; then
    SUDO=()
    [ "$(id -u)" -eq 0 ] || SUDO=(sudo -n env "PYTHONPATH=$PYTHONPATH" PYTHONDONTWRITEBYTECODE=1 ${LD_LIBRARY_PATH:+"LD_LIBRARY_PATH=$LD_LIBRARY_PATH"} ${PG_BIN:+"SPOOLWARDEN_PG_BIN=$PG_BIN"})
    # The tests that need real root, in one list: test_root_links.py, and the Enterprise cases collected only in a
    # run as root (enterprise_no_skip.py fails a root skip on Linux, so a run that is not root leaves them out)
    ROOT_TESTS=(
        tests/test_root_links.py
        tests/test_enterprise_c2_a_rootfs.py::test_f062_root_written_alerts_files_keep_the_state_folders_owner
        tests/test_enterprise_c2_a_rootfs.py::test_f062_a_folder_of_another_owner_renamed_in_as_events_is_refused
        "tests/test_enterprise_c2_a_rootfs.py::test_p1_root_commands_and_helper_ops_touch_service_folders_only_through_the_wrappers[real-root]"
        "tests/test_enterprise_c2_a_rootfs.py::test_p1_modules_apply_steps_and_pairing_touch_service_folders_only_through_the_wrappers[real-root]"
        tests/test_enterprise_pg_root_install.py
    )
    # Runner registrations can share one host. The root tests provision and remove the same system
    # PostgreSQL cluster and service accounts, so lock across checkouts, not under RUNNER_TEMP.
    # Don't let a service started by pytest inherit the lock. Leave the lock file in place.
    run root "$ROOT/server" "${SUDO[@]}" flock --close --verbose --timeout 120 --conflict-exit-code 75 \
        /run/spoolwarden-testenv-root.lock "${PYTEST[@]}" -p sw_pg \
        --junitxml="$RESULTS/root.xml" --basetemp="$RUN/t-root" "${ROOT_TESTS[@]}"
    if [ "$LAST_RC" -eq 75 ]; then
        echo "error: another root test suite held the host lock for more than 120s" >&2
    fi
fi
if [ "$WITH_KLIPPER" -eq 1 ]; then
    run klipper "$ROOT" bash tools/e2e/klipper.sh
fi
if [ "$WITH_LINT" -eq 1 ]; then
    # -S warning: the runner's shellcheck and a developer's differ in version; info notes must not turn CI red
    run shellcheck "$ROOT" bash -c 'shellcheck -S warning install/*.sh tools/*.sh printer-pack/*.sh tools/e2e/*.sh && echo "0 errors"'
fi

echo
echo "==> summary"
printf '%s\n' "${SUMMARY[@]}"
for t in "${FLAKY[@]}"; do echo "FLAKY $t"; done
echo "junit XML: $RESULTS"
exit "$FAILED"
