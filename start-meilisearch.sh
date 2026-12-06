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

# Only the first megabyte of stderr is kept. The upgrade error comes out at startup,
# so this is plenty, and the rest is drained so the engine never blocks on a full pipe.
CAPTURE_BYTES=1048576
WORK=""

cleanup() {
    [ -n "$WORK" ] && rm -rf "$WORK"
}
trap cleanup EXIT

stopping=false
child=""

forward_stop() {
    stopping=true
    [ -n "$child" ] && kill -TERM "$child" 2>/dev/null
}
trap forward_stop TERM INT

# Copies stderr to our own stderr as it arrives, and keeps the first CAPTURE_BYTES
# in $CAPTURE for upgrade_failed.
copy_stderr() {
    local line kept=0
    while [ "$kept" -lt "$CAPTURE_BYTES" ] && { IFS= read -r line || [ -n "$line" ]; }; do
        printf '%s\n' "$line" >&2
        printf '%s\n' "$line" >> "$CAPTURE"
        kept=$((kept + ${#line} + 1))
    done
    # past the cap, hand the rest to cat: bash read goes byte by byte on a pipe
    exec cat >&2
}

# Waits until the process is really gone. A trapped signal can end a plain wait early.
wait_for() {
    local pid=$1 status
    wait "$pid"
    status=$?
    while kill -0 "$pid" 2>/dev/null; do
        wait "$pid"
        status=$?
    done
    return "$status"
}

# True when the index is from an older version than the engine. Only then can a
# failed upgrade lead to a discard, so only then is stderr captured.
starts_from_older_index() {
    local index engine
    index="$(index_version)" || return 1
    engine="$(engine_version)" || return 1
    is_version "$index" && is_version "$engine" && older_than "$index" "$engine"
}

run_meilisearch() {
    local status reader fifo
    if starts_from_older_index; then
        if [ -z "$WORK" ]; then
            WORK="$(mktemp -d)" || exit 1
        fi
        CAPTURE="$WORK/stderr.log"
        fifo="$WORK/stderr.fifo"
        : > "$CAPTURE"
        rm -f "$fifo"
        mkfifo "$fifo" || exit 1
        copy_stderr < "$fifo" &
        reader=$!
        "$MEILI_BIN" --db-path "$DB_DIR" --http-addr 127.0.0.1:7700 2> "$fifo" &
        child=$!
        wait_for "$child"
        status=$?
        # the reader only ends once every writer has closed stderr, so this is the last line
        wait_for "$reader"
    else
        "$MEILI_BIN" --db-path "$DB_DIR" --http-addr 127.0.0.1:7700 &
        child=$!
        wait_for "$child"
        status=$?
    fi
    return "$status"
}

# Only a recognised Meilisearch upgrade refusal counts. The index has to be from an
# older version than the engine, and the message has to name this index's version.
# Anything else (bad key, port in use, disk full, a dump file that's missing) is left
# for supervisord to retry.
upgrade_failed() {
    local index
    starts_from_older_index || return 1
    index="$(index_version)" || return 1
    grep -qF "Database version $index is too old to be upgraded via \`--upgrade-db\`" "$CAPTURE"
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

cleanup
exec "$MEILI_BIN" --db-path "$DB_DIR" --http-addr 127.0.0.1:7700
