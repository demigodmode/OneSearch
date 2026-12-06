# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

import logging

import pytest

from app.config import legacy_meili_mode
from app.main import log_legacy_mode_notice


def test_missing_managed_flag_counts_as_legacy(monkeypatch):
    monkeypatch.delenv("ONESEARCH_MANAGED_MEILI", raising=False)

    assert legacy_meili_mode() is True


@pytest.mark.parametrize("value", ["false", "0", ""])
def test_flag_not_true_counts_as_legacy(monkeypatch, value):
    monkeypatch.setenv("ONESEARCH_MANAGED_MEILI", value)

    assert legacy_meili_mode() is True


def test_managed_flag_is_not_legacy(monkeypatch):
    monkeypatch.setenv("ONESEARCH_MANAGED_MEILI", "true")

    assert legacy_meili_mode() is False


def test_legacy_startup_logs_deprecation_warning(monkeypatch, caplog):
    monkeypatch.delenv("ONESEARCH_MANAGED_MEILI", raising=False)

    with caplog.at_level(logging.WARNING, logger="app.main"):
        log_legacy_mode_notice()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "deprecated" in warnings[0].getMessage()
    assert "future version" in warnings[0].getMessage()
    assert "https://onesearch.readthedocs.io/en/latest/getting-started/migrate-to-managed-meilisearch/" in warnings[0].getMessage()


def test_managed_startup_logs_no_legacy_warning(monkeypatch, caplog):
    monkeypatch.setenv("ONESEARCH_MANAGED_MEILI", "true")

    with caplog.at_level(logging.WARNING, logger="app.main"):
        log_legacy_mode_notice()

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
