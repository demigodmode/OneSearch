#!/bin/bash
# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

# Runs the managed Meilisearch.
#
# A newer Meilisearch can't read an index written by an older one, so it is told
# to upgrade the index in place on startup. If that doesn't work, the index is
# thrown away and Meilisearch starts empty. The index only holds what was
# extracted from the user's files, and the backend rebuilds it when it finds it empty.

set -u

MEILI_BIN="${ONESEARCH_MEILI_BIN:-/usr/local/bin/meilisearch}"
DB_PATH="${ONESEARCH_MEILI_DB_PATH:-/app/meili_data}"

export MEILI_UPGRADE_DB=true

engine_version() {
    "$MEILI_BIN" --version | awk '{print $NF}'
}

# Meilisearch's data directory is the one holding its VERSION file. We pass --db-path
# explicitly, which puts it at the root, but a database made without --db-path
# lives in data.ms/ and Meilisearch can't open it from the root.
# The folder is picked by its name, not by its VERSION file, so it stays the same
# while a discard is half done.
data_dir() {
    if [ -f "$DB_PATH/VERSION" ]; then
        echo "$DB_PATH"
    elif [ -d "$DB_PATH/data.ms" ]; then
        echo "$DB_PATH/data.ms"
    else
        echo "$DB_PATH"
    fi
}

DB_DIR="$(data_dir)"

index_version() {
    local file
    file="$DB_DIR/VERSION"
    [ -f "$file" ] && tr -d '[:space:]' < "$file"
}

is_version() {
    [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

# True when $1 is a strictly older version than $2. Plain string order is wrong for
# these (1.9.0 sorts after 1.59.0), so sort -V does the numeric compare.
older_than() {
    [ "$1" != "$2" ] && [ "$(printf '%s\n' "$1" "$2" | sort -V | head -n 1)" = "$1" ]
}

ERR_LOG="$(mktemp)" || exit 1
trap 'rm -f "$ERR_LOG"' EXIT

stopping=false
child=""

forward_stop() {
    stopping=true
    [ -n "$child" ] && kill -TERM "$child" 2>/dev/null
}
trap forward_stop TERM INT

run_meilisearch() {
    local status
    : > "$ERR_LOG"
    # stderr still reaches the logs, and a copy is kept to look for upgrade errors
    "$MEILI_BIN" --db-path "$DB_DIR" --http-addr 127.0.0.1:7700 2> >(tee "$ERR_LOG" >&2) &
    child=$!
    wait "$child"
    status=$?
    # wait comes back early when a trapped signal arrives, so collect the real exit
    while kill -0 "$child" 2>/dev/null; do
        wait "$child"
        status=$?
    done
    # also waits for the tee, so the copy is complete before we read it
    wait
    return "$status"
}

# Only a failed forward upgrade counts. The index has to be from an older version than
# the engine, and Meilisearch has to have printed an upgrade error. Anything else
# (bad key, port in use, disk full, a newer index) is left for supervisord to retry.
upgrade_failed() {
    local index engine
    index="$(index_version)" || return 1
    engine="$(engine_version)" || return 1
    is_version "$index" && is_version "$engine" || return 1
    older_than "$index" "$engine" || return 1
    grep -qi 'upgrad' "$ERR_LOG"
}

status=0
for attempt in 1 2; do
    run_meilisearch
    status=$?
    if [ "$stopping" = true ]; then
        exit 0
    fi
    if [ "$status" -eq 0 ]; then
        exit 0
    fi
    upgrade_failed || exit "$status"
    echo "Meilisearch could not upgrade the search index (upgrade failed, attempt $attempt)." >&2
done

echo "Discarding the search index written by Meilisearch $(index_version)." >&2
echo "OneSearch will rebuild it from your sources." >&2
# Only the database folder is cleared. In the data.ms layout its siblings are left alone.
if ! find "$DB_DIR" -mindepth 1 -delete; then
    echo "Could not clear $DB_DIR, so Meilisearch was not started. Check the folder's permissions." >&2
    exit 1
fi

rm -f "$ERR_LOG"
exec "$MEILI_BIN" --db-path "$DB_DIR" --http-addr 127.0.0.1:7700
