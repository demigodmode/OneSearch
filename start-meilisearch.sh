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
data_dir() {
    if [ -f "$DB_PATH/VERSION" ]; then
        echo "$DB_PATH"
    elif [ -f "$DB_PATH/data.ms/VERSION" ]; then
        echo "$DB_PATH/data.ms"
    else
        echo "$DB_PATH"
    fi
}

index_version() {
    local file
    file="$(data_dir)/VERSION"
    [ -f "$file" ] && tr -d '[:space:]' < "$file"
}

stopping=false
child=""

forward_stop() {
    stopping=true
    [ -n "$child" ] && kill -TERM "$child" 2>/dev/null
}
trap forward_stop TERM INT

run_meilisearch() {
    local status
    "$MEILI_BIN" --db-path "$(data_dir)" --http-addr 127.0.0.1:7700 &
    child=$!
    wait "$child"
    status=$?
    # wait comes back early when a trapped signal arrives, so collect the real exit
    while kill -0 "$child" 2>/dev/null; do
        wait "$child"
        status=$?
    done
    return "$status"
}

# Only an index from a different Meilisearch version counts as a failed upgrade.
# Anything else (bad key, port in use, disk full) is left for supervisord to retry.
upgrade_failed() {
    local index
    index="$(index_version)" || return 1
    [ -n "$index" ] && [ "$index" != "$(engine_version)" ]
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
find "$DB_PATH" -mindepth 1 -delete

exec "$MEILI_BIN" --db-path "$DB_PATH" --http-addr 127.0.0.1:7700
