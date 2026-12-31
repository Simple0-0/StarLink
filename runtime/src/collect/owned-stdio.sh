# Scoped to this single POSIX launch, locally or via SSH. The CLI may be busy
# and may never read EOF itself. Observe EOF independently of its event loop.
set -eu
umask 077
dir=$1
shift
case "$dir" in /*) ;; *) exit 72 ;; esac
leaf=${dir##*/}
case "$leaf" in starlink.????????????) ;; *) exit 72 ;; esac
case "${leaf#starlink.}" in *[!a-zA-Z0-9]*) exit 72 ;; esac
test -d "$dir" && test ! -L "$dir" || exit 72
mkdir "$dir/owned"
trap 'rm -rf -- "$dir"' EXIT
closed=0
trap 'closed=1' HUP INT TERM USR1
mkfifo "$dir/owned/input"
supervisor=$$
exec 3<&0
# The two open calls rendezvous at the FIFO. Only this supervisor's child
# (or its private process group where setsid is present) can be signalled.
if command -v setsid >/dev/null 2>&1; then
    setsid "$@" <"$dir/owned/input" 3<&- &
    child=$!
    target=-$child
else
    "$@" <"$dir/owned/input" 3<&- &
    child=$!
    target=$child
fi
(
    cat || :
    kill -USR1 "$supervisor" 2>/dev/null || :
) <&3 3<&- >"$dir/owned/input" 2>/dev/null &
relay=$!
exec 3<&-
rc=0
if test "$closed" = 0; then
    wait "$child" || rc=$?
fi
trap '' HUP INT TERM USR1
if test "$closed" = 1; then
    # Give EOF-aware clients a chance to close the conversation normally.
    if kill -0 "$target" 2>/dev/null; then sleep 1; fi
    if kill -TERM "$target" 2>/dev/null; then sleep 1; fi
    kill -KILL "$target" 2>/dev/null || :
    wait "$child" 2>/dev/null || :
fi
kill -TERM "$relay" 2>/dev/null || :
wait "$relay" 2>/dev/null || :
exit "$rc"
