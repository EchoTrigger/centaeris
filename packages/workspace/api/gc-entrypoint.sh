#!/bin/sh
set -eu

# PID 1 must interrupt wait, forward the stop signal and reap the current child.
# A foreground sleep would defer the shell's trap until the next daily run.
child=
stopping=0
stop() {
  stopping=1
  if [ -n "$child" ]; then
    trap '' TERM INT
    kill -TERM "$child" 2>/dev/null || :
    wait "$child" 2>/dev/null || :
    exit 0
  fi
}
trap stop TERM INT

run_child() {
  [ "$stopping" -eq 0 ] || exit 0
  "$@" &
  child=$!
  # A signal can arrive between spawning the process and recording its PID.
  [ "$stopping" -eq 0 ] || stop
  status=0
  wait "$child" || status=$?
  child=
  return "$status"
}

while true; do
  if ! run_child python manage.py gc_deleted_resources; then
    printf '%s\n' 'GC failed; waiting until the next scheduled attempt' >&2
  fi
  if ! run_child python manage.py clearsessions; then
    printf '%s\n' 'Session cleanup failed; waiting until the next scheduled attempt' >&2
  fi
  run_child sleep 86400
done
