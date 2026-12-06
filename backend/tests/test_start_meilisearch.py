# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for the managed Meilisearch start script, using a stand-in binary."""

import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="the start script is a bash script for the Linux image",
)

SCRIPT = Path("start-meilisearch.sh").resolve()
ENGINE = "1.59.0"

# Pretends to be Meilisearch 1.59.0. An index from another version only opens with
# MEILI_UPGRADE_DB set, and the first FAKE_UPGRADE_FAILS upgrade attempts fail.
FAKE_MEILISEARCH = """#!/bin/bash
if [ "$1" = "--version" ]; then echo "meilisearch 1.59.0"; exit 0; fi
db="$2"
[ -n "${FAKE_TMP_PROBE:-}" ] && ls -A "${TMPDIR:-/tmp}" > "$FAKE_TMP_PROBE"
echo "run upgrade_db=${MEILI_UPGRADE_DB:-unset} threads=${MEILI_MAX_INDEXING_THREADS:-unset} memory=${MEILI_MAX_INDEXING_MEMORY:-unset}" >> "$FAKE_LOG"
# Meilisearch checks the master key before it touches the database
if [ "${MEILI_ENV:-}" = "production" ] && [ "${#MEILI_MASTER_KEY}" -lt 16 ]; then
    echo "The master key must be at least 16 bytes in a production environment. The provided key is only ${#MEILI_MASTER_KEY} bytes." >&2
    exit 1
fi
if [ -f "$db/VERSION" ] && [ "$(tr -d '[:space:]' < "$db/VERSION")" != "1.59.0" ]; then
    [ "${MEILI_UPGRADE_DB:-}" = "true" ] || { echo "database version is incompatible" >&2; exit 1; }
    v="$(tr -d '[:space:]' < "$db/VERSION")"
    fail() {
        if [ -n "${FAKE_NOISE_BEFORE:-}" ]; then yes "migration progress detail" | head -c "$FAKE_NOISE_BEFORE" >&2; fi
        if [ -n "${FAKE_LONG_LINE:-}" ]; then head -c "$FAKE_LONG_LINE" /dev/zero | tr '\\0' x >&2; fi
        if [ "${FAKE_LATE_LINE:-no}" = "yes" ]; then ( sleep 0.5; echo "$1" >&2 ) & else echo "$1" >&2; fi
        if [ -n "${FAKE_NOISE:-}" ]; then yes "migration progress detail" | head -c "$FAKE_NOISE" >&2; fi
        exit 1
    }
    [ "${FAKE_UNRELATED_ERROR:-no}" = "yes" ] && fail "ERROR could not read the dump /data/pre-upgrade.dump: No such file or directory (os error 2)"
    attempt=$(wc -l < "$FAKE_LOG")
    [ "$attempt" -le "${FAKE_UPGRADE_FAILS:-0}" ] && fail "ERROR Database version $v is too old to be upgraded via \\`--upgrade-db\\`. Please generate a dump using the v$v and import it in the v1.59.0"
    [ "${FAKE_HANG:-no}" = "yes" ] && exec sleep 30
    echo "1.59.0" > "$db/VERSION"
    exit 0
fi
[ "${FAKE_ALWAYS_FAILS:-no}" = "yes" ] && exit 1
mkdir -p "$db"
echo "1.59.0" > "$db/VERSION"
exit 0
"""


@pytest.fixture
def meili(tmp_path):
    binary = tmp_path / "meilisearch"
    binary.write_text(FAKE_MEILISEARCH)
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    db = tmp_path / "meili_data"
    (db / "indexes").mkdir(parents=True)
    (db / "indexes" / "documents.mdb").write_text("index data")
    log = tmp_path / "runs.log"

    def env_for(**extra):
        return {
            **os.environ,
            "ONESEARCH_MEILI_BIN": str(binary),
            "ONESEARCH_MEILI_DB_PATH": str(db),
            "FAKE_LOG": str(log),
            **extra,
        }

    def run(**extra):
        result = subprocess.run(
            ["bash", str(SCRIPT)], env=env_for(**extra), capture_output=True, text=True, timeout=30
        )
        runs = log.read_text().splitlines() if log.exists() else []
        return result, runs

    def start(**extra):
        return subprocess.Popen(
            ["bash", str(SCRIPT)], env=env_for(**extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )

    return db, run, start, log


def _wait_for_lines(path, count, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and len(path.read_text().splitlines()) >= count:
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} never reached {count} lines")


def test_a_current_index_starts_with_the_upgrade_setting_on(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text(f"{ENGINE}\n")

    result, runs = run()

    assert result.returncode == 0
    assert runs == ["run upgrade_db=true threads=unset memory=unset"]
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"


def test_an_older_index_is_upgraded_in_place(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.12.8\n")

    result, runs = run()

    assert result.returncode == 0
    assert len(runs) == 1
    assert (db / "VERSION").read_text().strip() == ENGINE
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"


def test_an_older_index_in_the_data_ms_folder_is_upgraded_in_place(meili):
    # v1.59 writes its VERSION inside data.ms/ when it isn't given --db-path
    db, run, _, _ = meili
    (db / "data.ms").mkdir()
    (db / "data.ms" / "VERSION").write_text("1.12.8\n")

    result, runs = run()

    assert result.returncode == 0
    assert len(runs) == 1
    assert (db / "data.ms" / "VERSION").read_text().strip() == ENGINE
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"


def test_a_failed_upgrade_that_works_on_the_next_try_keeps_the_index(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    result, runs = run(FAKE_UPGRADE_FAILS="1")

    assert result.returncode == 0
    assert len(runs) == 2
    assert "could not upgrade" in result.stderr
    assert (db / "VERSION").read_text().strip() == ENGINE
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"


def test_an_index_that_cannot_be_upgraded_is_discarded_and_meilisearch_starts_empty(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    result, runs = run(FAKE_UPGRADE_FAILS="99")

    assert result.returncode == 0
    assert len(runs) == 3  # two attempts at the upgrade, then a clean start
    assert not (db / "indexes").exists()
    assert (db / "VERSION").read_text().strip() == ENGINE
    assert "Discarding the search index written by Meilisearch 1.9.0" in result.stderr
    assert "rebuild it from your sources" in result.stderr


def test_a_discard_in_the_data_ms_folder_leaves_the_siblings_alone(meili):
    db, run, _, _ = meili
    (db / "data.ms").mkdir()
    (db / "data.ms" / "VERSION").write_text("1.9.0\n")
    (db / "snapshots").mkdir()
    (db / "snapshots" / "nightly.snapshot").write_text("backup")

    result, runs = run(FAKE_UPGRADE_FAILS="99")

    assert result.returncode == 0
    assert not (db / "data.ms" / "indexes").exists()
    assert (db / "snapshots" / "nightly.snapshot").read_text() == "backup"
    # the engine starts in the same folder it was cleared in
    assert (db / "data.ms" / "VERSION").read_text().strip() == ENGINE
    assert not (db / "VERSION").exists()


def test_a_failed_cleanup_does_not_start_meilisearch(meili):
    if os.geteuid() == 0:
        pytest.skip("root can delete files in read-only folders")
    db, run, _, _ = meili
    locked = db / "data.ms" / "locked"
    locked.mkdir(parents=True)
    (locked / "documents.mdb").write_text("index data")
    (db / "data.ms" / "VERSION").write_text("1.9.0\n")
    locked.chmod(0o500)
    try:
        result, runs = run(FAKE_UPGRADE_FAILS="99")
    finally:
        locked.chmod(0o700)

    assert result.returncode != 0
    assert len(runs) == 2  # the two upgrade attempts, no start after the failed cleanup
    assert "Could not clear" in result.stderr


def test_an_index_from_a_newer_version_is_never_discarded(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.60.0\n")

    # the failure message mentions the upgrade, so only the version check keeps the index
    result, runs = run(FAKE_UPGRADE_FAILS="99")

    assert result.returncode == 1
    assert len(runs) == 1
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"
    assert (db / "VERSION").read_text().strip() == "1.60.0"


def test_versions_are_compared_as_numbers(meili):
    # "1.9.0" sorts after "1.59.0" as text, so only a numeric comparison finds it older
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    result, runs = run(FAKE_UPGRADE_FAILS="99")

    assert result.returncode == 0
    assert not (db / "indexes").exists()
    assert (db / "VERSION").read_text().strip() == ENGINE


def test_a_bad_master_key_leaves_an_old_index_alone(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.12.8\n")

    result, runs = run(MEILI_ENV="production", MEILI_MASTER_KEY="short")

    assert result.returncode == 1
    assert len(runs) == 1  # no retries, and nothing is discarded
    assert "must be at least 16 bytes" in result.stderr
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"
    assert (db / "VERSION").read_text().strip() == "1.12.8"


def test_a_failure_that_is_not_about_the_index_version_keeps_the_index(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text(f"{ENGINE}\n")

    result, runs = run(FAKE_ALWAYS_FAILS="yes")

    assert result.returncode == 1
    assert len(runs) == 1
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"


def test_a_first_start_with_no_index_version_just_starts(meili):
    db, run, _, _ = meili
    shutil.rmtree(db / "indexes")

    result, runs = run()

    assert result.returncode == 0
    assert len(runs) == 1


def test_sizing_variables_reach_meilisearch(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text(f"{ENGINE}\n")

    result, runs = run(MEILI_MAX_INDEXING_THREADS="2", MEILI_MAX_INDEXING_MEMORY="1073741824")

    assert runs == ["run upgrade_db=true threads=2 memory=1073741824"]


def test_stopping_during_an_upgrade_exits_cleanly_and_keeps_the_index(meili):
    db, _, start, log = meili
    (db / "VERSION").write_text("1.12.8\n")
    proc = start(FAKE_HANG="yes")
    _wait_for_lines(log, 1)

    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=10)

    assert proc.returncode == 0
    assert "could not upgrade" not in err
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"
    assert (db / "VERSION").read_text().strip() == "1.12.8"
    assert len(log.read_text().splitlines()) == 1


def test_an_unrelated_error_that_mentions_an_upgrade_file_never_discards(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    first, runs = run(FAKE_UNRELATED_ERROR="yes")
    second, runs = run(FAKE_UNRELATED_ERROR="yes")

    assert first.returncode == 1 and second.returncode == 1
    assert len(runs) == 2
    assert "pre-upgrade.dump" in first.stderr
    assert "Discarding" not in first.stderr and "Discarding" not in second.stderr
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"
    assert (db / "VERSION").read_text().strip() == "1.9.0"


def test_an_unrecognised_upgrade_error_is_not_retried_inside_the_wrapper(meili):
    # supervisord retries it, the wrapper doesn't
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.12.8\n")

    result, runs = run(FAKE_UNRELATED_ERROR="yes")

    assert result.returncode == 1
    assert len(runs) == 1
    assert (db / "indexes" / "documents.mdb").read_text() == "index data"


def test_a_healthy_start_does_not_capture_stderr(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text(f"{ENGINE}\n")
    tmp = db.parent / "wrapper-tmp"
    tmp.mkdir()
    probe = db.parent / "tmp-probe.txt"

    result, runs = run(TMPDIR=str(tmp), FAKE_TMP_PROBE=str(probe))

    assert result.returncode == 0
    assert probe.read_text() == ""
    assert list(tmp.iterdir()) == []


def test_a_long_upgrade_log_does_not_block_the_engine_and_still_reaches_stderr(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    # 3 MB of noise after the recognised error: the engine must not block, and the
    # error sits in the first megabyte, so the discard still happens
    result, runs = run(FAKE_UPGRADE_FAILS="99", FAKE_NOISE="3145728")

    assert result.returncode == 0
    assert "Discarding the search index written by Meilisearch 1.9.0" in result.stderr
    assert result.stderr.count("migration progress detail") > 40000


def test_a_refusal_after_several_megabytes_of_noise_still_discards(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    result, runs = run(FAKE_UPGRADE_FAILS="99", FAKE_NOISE_BEFORE="3145728")

    assert result.returncode == 0
    assert len(runs) == 3
    assert "Discarding the search index written by Meilisearch 1.9.0" in result.stderr
    assert result.stderr.count("migration progress detail") > 40000
    assert not (db / "indexes").exists()


def test_a_refusal_at_the_end_of_an_unterminated_multi_megabyte_line_still_discards(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    result, runs = run(FAKE_UPGRADE_FAILS="99", FAKE_LONG_LINE="3145728")

    assert result.returncode == 0
    assert len(runs) == 3
    assert "Discarding the search index written by Meilisearch 1.9.0" in result.stderr
    # the two upgrade attempts each forward their long line; the final start is not captured
    assert result.stderr.count("x" * 3145728) == 2
    assert not (db / "indexes").exists()


def test_a_final_error_line_that_arrives_after_the_engine_exits_still_counts(meili):
    db, run, _, _ = meili
    (db / "VERSION").write_text("1.9.0\n")

    # the engine exits at once, the error comes from a child that still holds stderr open
    result, runs = run(FAKE_UPGRADE_FAILS="99", FAKE_LATE_LINE="yes")

    assert result.returncode == 0
    assert len(runs) == 3
    assert "Discarding the search index" in result.stderr
    assert not (db / "indexes").exists()
