# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Checks the backend CI workflow runs live Meilisearch on both supported versions."""

from pathlib import Path

import yaml

WORKFLOW = Path(".github/workflows/backend-tests.yml")


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _meili_image(job):
    return job["services"]["meilisearch"]["image"]


def test_required_check_names_are_unchanged():
    # branch protection points at these names, so the matrix must keep producing them
    jobs = _jobs()
    matrix = jobs["test"]["strategy"]["matrix"]["python"]
    assert matrix == ["3.11", "3.12", "3.13"]
    assert jobs["test"]["name"] == "${{ matrix.python == '3.13' && 'test' || format('test (Python {0})', matrix.python) }}"


def test_main_backend_tests_run_against_meilisearch_v1_59():
    assert _meili_image(_jobs()["test"]) == "getmeili/meilisearch:v1.59"


def test_legacy_meilisearch_v1_12_still_runs_the_live_tests():
    job = _jobs()["meilisearch-v1-12"]
    assert _meili_image(job) == "getmeili/meilisearch:v1.12"
    run_step = next(step for step in job["steps"] if step.get("name") == "Run live Meilisearch tests")
    assert "backend/tests/test_meilisearch_integration.py" in run_step["run"]


def test_cli_and_shared_steps_run_in_the_python_matrix_job():
    jobs = _jobs()
    wanted = {"Run CLI tests", "Run shared tests", "Build onesearch-cli package", "Upload onesearch-cli artifacts"}
    test_steps = {step.get("name") for step in jobs["test"]["steps"]}
    legacy_steps = {step.get("name") for step in jobs["meilisearch-v1-12"]["steps"]}
    assert wanted <= test_steps
    assert not wanted & legacy_steps
