# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""`onesearch status <id>` has to show a background reindex that is running or failed."""

import json

from click.testing import CliRunner

from onesearch.context import Context
from onesearch.main import cli


class FakeAPI:
    def __init__(self, detail):
        self.detail = detail

    def source_status(self, source_id):
        return {
            "source_id": source_id,
            "source_name": "Docs",
            "total_files": 3,
            "successful": 3,
            "failed": 0,
            "skipped": 0,
            "last_indexed_at": None,
            "failed_files": [],
            **self.detail,
        }


def _invoke(monkeypatch, detail, args):
    monkeypatch.setattr(Context, "get_api", lambda self: FakeAPI(detail))
    return CliRunner().invoke(cli, ["--url", "http://testserver", "status", "docs", *args], obj=Context())


def test_running_reindex_is_shown(monkeypatch):
    result = _invoke(monkeypatch, {"indexing": True, "last_reindex_error": None}, [])

    assert result.exit_code == 0, result.output
    assert "Reindex running" in result.output
    assert "Last reindex failed" not in result.output


def test_last_failed_reindex_is_shown_with_its_reason(monkeypatch):
    detail = {
        "indexing": False,
        "last_reindex_error": {
            "message": "Root path does not exist: /data/gone",
            "at": "2026-12-05T10:15:00+00:00",
        },
    }

    result = _invoke(monkeypatch, detail, [])

    assert result.exit_code == 0, result.output
    assert "Last reindex failed" in result.output
    assert "Root path does not exist: /data/gone" in " ".join(result.output.split())
    assert "Reindex running" not in result.output


def test_json_output_carries_the_run_state(monkeypatch):
    detail = {
        "indexing": False,
        "last_reindex_error": {"message": "share went away", "at": "2026-12-05T10:15:00+00:00"},
    }

    result = _invoke(monkeypatch, detail, ["--json"])

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["indexing"] is False
    assert data["last_reindex_error"]["message"] == "share went away"
