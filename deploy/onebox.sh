#!/bin/bash
# Everything in ONE container: Postgres, Redis and our own program (tomato/onebox.py).
#
# For a host that gives us one small server with one disk, like the free plan of Railway. On a
# server of our own, docker-compose.yml gives every program a container of its own instead.
#
# It needs a disk ("volume"), at /data. Whatever is not on the disk is gone after a restart.
# If DATABASE_URL or REDIS_URL is set, that one is used, and we don't start our own.
# With SELF_TEST=yes it checks itself after the start and writes the result into the log.
set -euo pipefail

DISK=${RAILWAY_VOLUME_MOUNT_PATH:-/data}
export PORT=${PORT:-8080}
stores=() app='' test=''                    # the process numbers of Postgres and Redis, our program, the self-test

say() { echo "onebox: $*"; }
home_of() { getent passwd "$1" | cut -d: -f6; }
# Runs a program as a powerless user (with that user's own home folder), and waits for it.
as() { local who=$1; shift; HOME=$(home_of "$who") setpriv --reuid="$who" --regid="$who" --init-groups -- "$@"; }
# The same for programs that run in the background (with "&" behind it). "exec" turns the helper shell
# itself into the program. So $! is the program's own number, and our "please stop" reaches it.
become() { local who=$1; shift; HOME=$(home_of "$who") exec setpriv --reuid="$who" --regid="$who" --init-groups -- "$@"; }
random() { od -An -N8 -tx1 /dev/urandom | tr -d ' \n'; }

# Two small stores with one user need no passwords, because nobody outside this container can
# reach them: Postgres has no network address at all, and Redis listens only to this container.
start_redis() {
  mkdir -p "$DISK/redis"
  chown -R redis: "$DISK/redis"
  become redis redis-server --bind 127.0.0.1 --dir "$DISK/redis" --appendonly yes --save "" \
    --auto-aof-rewrite-min-size 8mb --maxmemory 64mb --loglevel warning &
  stores+=($!)
  export REDIS_URL=redis://127.0.0.1:6379/0
}

start_postgres() {
  local bin data="$DISK/postgres"
  bin=$(dirname "$(find /usr/lib/postgresql -name initdb | sort | tail -1)")
  if [ ! -s "$data/PG_VERSION" ]; then
    say "first start: creating the database"
    mkdir -p "$data"
    chown postgres: "$data"
    as postgres "$bin/initdb" -D "$data" --encoding=UTF8 --locale=C.UTF-8 --auth=trust > /dev/null
  fi
  mkdir -p /run/postgresql
  chown postgres: /run/postgresql
  rm -f "$data/postmaster.pid"              # left over if the last container was switched off hard
  # Its defaults are made for a bigger computer. These fit into a few dozen megabytes.
  become postgres "$bin/postgres" -D "$data" -c listen_addresses= -c unix_socket_directories=/run/postgresql \
    -c shared_buffers=32MB -c max_connections=60 -c maintenance_work_mem=32MB -c jit=off \
    -c max_wal_size=64MB -c min_wal_size=32MB -c wal_level=minimal -c max_wal_senders=0 \
    -c max_parallel_workers_per_gather=0 -c max_logical_replication_workers=0 -c autovacuum_max_workers=1 \
    -c log_min_messages=warning &
  stores+=($!)
  until as postgres pg_isready -q -h /run/postgresql; do
    kill -0 "${stores[-1]}" 2> /dev/null || { say "Postgres did not start"; return 1; }
    sleep 0.2
  done
  sql() { PGOPTIONS="-c client_min_messages=warning" as postgres psql -qAt -v ON_ERROR_STOP=1 -h /run/postgresql "$@"; }
  if [ -z "$(sql -d postgres -c "SELECT 1 FROM pg_database WHERE datname = 'tomato'")" ]; then
    sql -d postgres -c "DROP ROLE IF EXISTS tomato" -c "CREATE ROLE tomato LOGIN" -c "CREATE DATABASE tomato OWNER tomato"
  fi
  # Only Postgres' own administrator may add these two. Afterwards our program finds them there.
  sql -d tomato -c "CREATE EXTENSION IF NOT EXISTS vector" -c "CREATE EXTENSION IF NOT EXISTS pgcrypto"
  export DATABASE_URL="postgresql://tomato@/tomato?host=/run/postgresql"
}

# The visitors' keys must stay the same after a restart, so they live on the disk. The admin's key
# is a real secret. It comes from the host's settings, and without it nobody is let in as admin.
visitors_keys() {
  local file="$DISK/visitors-keys" tester viewer
  [ -s "$file" ] || (umask 077; echo "try-$(random) look-$(random)" > "$file")
  read -r tester viewer < "$file"
  export TESTER_TOKEN=${TESTER_TOKEN:-$tester} VIEWER_TOKEN=${VIEWER_TOKEN:-$viewer}
}

stop() {                                    # our program first: it finishes the answers it is giving
  [ -z "$test" ] || kill -TERM "$test" 2> /dev/null || true
  [ -z "$app" ] || { kill -TERM "$app" 2> /dev/null || true; wait "$app" || true; }
  # For Postgres INT means: send everybody home, write everything down, stop. Redis does the same.
  [ ${#stores[@]} -eq 0 ] || kill -INT "${stores[@]}" 2> /dev/null || true
  wait || true
  app='' test='' stores=()
}

start() {
  [ -z "$own_redis" ] || start_redis || return 1
  [ -z "$own_postgres" ] || start_postgres || return 1
  become appuser uvicorn tomato.onebox:app --host 0.0.0.0 --port "$PORT" --timeout-graceful-shutdown 10 &
  app=$!
  if [ -n "${SELF_TEST:-}" ]; then
    become appuser python -m tomato.tools.selftest &
    test=$!
    unset SELF_TEST                         # only once, not again after a part fell over
  fi
}

main() {
  own_redis=$([ -n "${REDIS_URL:-}" ] || echo yes)
  own_postgres=$([ -n "${DATABASE_URL:-}" ] || echo yes)
  if [ -n "$own_redis$own_postgres" ] && ! mountpoint -q "$DISK"; then
    say "WARNING: there is no disk at $DISK. Everything will be forgotten at the next restart."
  fi
  mkdir -p "$DISK"
  visitors_keys
  case ${ADMIN_TOKEN:-change-me} in
    change-me) say "ADMIN_TOKEN is not set, so nobody can sign in as admin." ;;
  esac
  # The eval runner and the agent talk to the gateway like everybody else: through the front door.
  export GATEWAY_URL="http://127.0.0.1:$PORT" CONTROL_URL="http://127.0.0.1:$PORT"
  trap 'trap - TERM INT; say "stopping"; stop; exit 0' TERM INT

  # If a program falls over, everything is started again right here. The host could do that, too,
  # but Railway's free plan does it only 10 times. After 5 failures in a row we give up and say so.
  local failures=0 since
  while [ $failures -lt 5 ]; do
    since=$SECONDS
    start && wait -n "$app" "${stores[@]}" || true      # until one of them ends, which should never happen
    say "one of the programs ended. Starting everything again."
    stop
    if [ $((SECONDS - since)) -gt 60 ]; then failures=0; else failures=$((failures + 1)); fi
    sleep $((failures * 2))
  done
  say "it doesn't stay up. The reason is in the lines above."
  exit 1
}

# "source deploy/onebox.sh" only loads the functions, for tests.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main
fi
