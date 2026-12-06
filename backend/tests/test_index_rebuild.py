# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for rebuilding the search index when it has gone missing."""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from meilisearch.errors import MeilisearchApiError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.models import Agent, AgentJob, AppSetting, Base, IndexedFile, Source
from app.services import index_rebuild
from app.services.index_rebuild import (
    GENERATION_KEY,
    STATE_KEY,
    IndexRebuildService,
    rebuild_status,
    start_index_rebuild_if_enabled,
)
from app.services.full_reindex_flags import needs_full_reindex
from app.services.reindex_errors import record_reindex_error, reindex_errors
from app.services.scheduler import source_lock_held


def meili_api_error(code, status_code=400):
    body = {"message": f"fake {code}", "code": code, "type": "invalid_request"}
    return MeilisearchApiError("error", SimpleNamespace(status_code=status_code, text=json.dumps(body)))


def v112_rejects_upgrade_task_type():
    # what a v1.12 engine answers to types=upgradeDatabase, checked against a live 1.12.8
    return meili_api_error("invalid_task_types")


class FakeSearch:
    def __init__(self, documents=0, upgrading_for=0, unreachable_for=0, connected=True,
                 upgrade_failed=False, task_query_errors=0, indexing_for=0, task_query_exc=None,
                 task_query_always=None, generation=None):
        self.documents = documents
        self.generation = generation
        self.upgrading_for = upgrading_for
        self.unreachable_for = unreachable_for
        self.upgrade_failed = upgrade_failed
        self.task_query_errors = task_query_errors
        self.task_query_exc = task_query_exc
        self.task_query_always = task_query_always
        self.indexing_for = indexing_for
        self.index = object() if connected else None
        self.client = SimpleNamespace(get_tasks=self._get_tasks)

    def _get_tasks(self, params):
        assert params["types"] == ["upgradeDatabase"]
        if self.task_query_always is not None:
            raise self.task_query_always
        if self.task_query_errors > 0:
            self.task_query_errors -= 1
            raise self.task_query_exc or RuntimeError("tasks endpoint is down")
        if self.upgrading_for > 0:
            self.upgrading_for -= 1
            return {"results": [{"status": "processing"}]}
        if self.upgrade_failed:
            return {"results": [{"uid": 7, "status": "failed", "error": {"message": "upgrade broke"}}]}
        return {"results": []}

    def health_check(self):
        if self.unreachable_for > 0:
            self.unreachable_for -= 1
            return {"status": "error", "error": "Meilisearch health check failed"}
        # like the real service: counts only come back once the index is set up
        documents = self.documents if self.index is not None else 0
        indexing = False
        if self.indexing_for > 0:
            self.indexing_for -= 1
            indexing = True
        return {"status": "available", "document_count": documents, "is_indexing": indexing}

    def connect(self):
        self.index = object()
        return True

    def index_generation(self):
        return self.generation


@pytest.fixture(autouse=True)
def auto_rebuild_on(monkeypatch):
    # conftest turns it off for the whole suite; these tests are about the rebuild itself
    monkeypatch.setattr(settings, "index_auto_rebuild", True)


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def db(engine):
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def add_source(db, source_id, indexed=True, location_type="local"):
    kwargs = {}
    if location_type == "agent":
        kwargs = {"location_type": "agent", "agent_id": "agent-1", "processing_mode": "on_agent"}
    db.add(Source(id=source_id, name=source_id, root_path=f"/data/{source_id}", **kwargs))
    if indexed:
        db.add(IndexedFile(source_id=source_id, path=f"/data/{source_id}/a.txt", status="success"))
    db.commit()


@pytest.fixture
def dispatched(monkeypatch, engine):
    """Records each full reindex the rebuild asks for, in order."""
    calls = []

    class FakeDispatcher:
        def __init__(self, db, search):
            self.db = db

        async def dispatch(self, source_id, reason, full=False):
            calls.append({
                "source": source_id,
                "reason": reason,
                "full": full,
                "completed_before": rebuild_status(self.db)["completed_sources"],
                "lock_held": source_lock_held(source_id),
            })
            if source_id == "explodes":
                raise RuntimeError("boom")
            if source_id == "docs":
                # a source added mid-rebuild must not be part of it
                self.db.add(Source(id="added-later", name="later", root_path="/data/later"))
                self.db.commit()

    monkeypatch.setattr(index_rebuild, "ScanDispatcher", FakeDispatcher)
    return calls


def service(engine, search, **kwargs):
    return IndexRebuildService(engine, search, poll_seconds=0, **kwargs)


def test_an_empty_index_with_previously_indexed_files_is_rebuilt(engine, db, dispatched):
    add_source(db, "docs")
    add_source(db, "photos")

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True

    assert [(c["source"], c["reason"], c["full"]) for c in dispatched] == [
        ("docs", "schedule", True),
        ("photos", "schedule", True),
    ]
    assert [c["completed_before"] for c in dispatched] == [0, 1]
    assert rebuild_status(db) == index_rebuild.IDLE


def test_local_sources_are_reindexed_under_their_source_lock(engine, db, dispatched):
    add_source(db, "docs")

    service(engine, FakeSearch(documents=0)).run_if_needed()

    assert dispatched[0]["lock_held"] is True
    assert source_lock_held("docs") is False


def test_a_source_added_during_the_rebuild_is_not_part_of_it(engine, db, dispatched):
    add_source(db, "docs")

    service(engine, FakeSearch(documents=0)).run_if_needed()

    assert [c["source"] for c in dispatched] == ["docs"]


def test_an_index_with_documents_is_left_alone(engine, db, dispatched):
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=5)).run_if_needed() is False
    assert dispatched == []


def test_a_fresh_install_with_nothing_indexed_is_left_alone(engine, db, dispatched):
    add_source(db, "docs", indexed=False)

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is False
    assert dispatched == []


def test_it_waits_for_an_in_place_upgrade_before_judging_the_index(engine, db, dispatched):
    add_source(db, "docs")
    search = FakeSearch(documents=0, upgrading_for=3)
    upgrade_health = search.health_check

    def health_after_upgrade():
        # an upgrading index can look empty; once it's done the documents are back
        if search.upgrading_for > 0:
            return upgrade_health()
        return {"status": "available", "document_count": 9, "is_indexing": False}

    search.health_check = health_after_upgrade

    assert service(engine, search).run_if_needed() is False
    assert dispatched == []


def test_a_backend_that_started_before_meilisearch_does_not_read_an_empty_index(engine, db, dispatched):
    # The health client works before the index is set up, so health looks available
    # with zero documents. Only connect() sets the index and the real counts.
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=40, connected=False)).run_if_needed() is False
    assert dispatched == []


def test_it_waits_for_meilisearch_to_come_up(engine, db, dispatched):
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=0, unreachable_for=2)).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["docs"]


def test_it_keeps_retrying_past_the_old_ten_minute_limit(engine, db, dispatched):
    add_source(db, "docs")
    # far more polls than the old 600 s deadline allowed
    search = FakeSearch(documents=0, unreachable_for=5000)

    assert service(engine, search).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["docs"]


def test_a_saved_rebuild_keeps_retrying_when_meilisearch_is_slow_to_come_back(engine, db, dispatched):
    add_source(db, "photos")
    db.add(AppSetting(key=STATE_KEY, value=json.dumps(
        {"started_at": "2026-10-07T00:00:00+00:00", "total": 1, "pending": ["photos"]}
    )))
    db.commit()

    assert service(engine, FakeSearch(documents=40, unreachable_for=5000)).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["photos"]


def test_an_engine_with_a_failed_upgrade_is_not_rebuilt_against(engine, db, dispatched):
    add_source(db, "docs")
    search = FakeSearch(documents=0, upgrade_failed=True)

    class HoldingService(IndexRebuildService):
        polls = 0

        def _backoff(self, attempt):
            # the failed task stays failed, so this is where the worker sits; stop after a few
            self.polls += 1
            if self.polls == 3:
                raise SimulatedRestartError()

    # the failed task stays failed, so the worker holds off until the process goes away
    with pytest.raises(SimulatedRestartError):
        HoldingService(engine, search, poll_seconds=0).run_if_needed()

    assert dispatched == []
    assert rebuild_status(db) == index_rebuild.IDLE


def test_a_failed_upgrade_is_reported_to_admins(engine, db, dispatched):
    add_source(db, "docs")
    search = FakeSearch(documents=0, upgrade_failed=True)
    flag = index_rebuild.index_upgrade_failure(search)

    assert flag["task_uid"] == 7
    assert "upgrade broke" in flag["message"]
    assert "restart" in flag["action"].lower()


@pytest.mark.parametrize("legacy, auto_rebuild, expected, not_expected", [
    (False, True, "restart onesearch", "container"),
    (False, False, "full reindex", "container"),
    (True, True, "restart the meilisearch container", "restart onesearch"),
    (True, False, "full reindex", "restart onesearch"),
])
def test_the_upgrade_failure_action_matches_the_setup(monkeypatch, engine, legacy, auto_rebuild, expected, not_expected):
    monkeypatch.setattr(index_rebuild, "legacy_meili_mode", lambda: legacy)
    monkeypatch.setattr(settings, "index_auto_rebuild", auto_rebuild)

    action = index_rebuild.index_upgrade_failure(FakeSearch(upgrade_failed=True))["action"].lower()

    assert expected in action
    assert not_expected not in action
    assert ("rebuilds the index" in action) is auto_rebuild


def test_no_upgrade_failure_is_reported_when_the_upgrade_is_fine(engine, db, dispatched):
    assert index_rebuild.index_upgrade_failure(FakeSearch(documents=3)) is None


def test_an_upgrade_task_query_error_is_retried_not_taken_as_no_upgrade(engine, db, dispatched):
    add_source(db, "docs")
    # the first two checks can't read the task list, so the index must not be trusted yet
    search = FakeSearch(documents=0, task_query_errors=2)

    assert service(engine, search).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["docs"]
    assert search.task_query_errors == 0


def test_a_v112_engine_is_not_held_back_by_the_upgrade_task_query(engine, db, dispatched):
    add_source(db, "docs")
    # v1.12 has no upgradeDatabase task kind, so every check gets this answer
    search = FakeSearch(documents=0, task_query_always=v112_rejects_upgrade_task_type())

    assert service(engine, search).run_if_needed() is True

    assert [call["source"] for call in dispatched] == ["docs"]


def test_a_v112_engine_has_no_upgrade_failure_to_report(engine, db, dispatched):
    assert index_rebuild.index_upgrade_failure(
        FakeSearch(documents=3, task_query_always=v112_rejects_upgrade_task_type())
    ) is None


def test_an_auth_error_on_the_upgrade_task_query_is_still_retried(engine, db, dispatched):
    add_source(db, "docs")
    search = FakeSearch(
        documents=0, task_query_errors=2, task_query_exc=meili_api_error("invalid_api_key", 403)
    )

    assert service(engine, search).run_if_needed() is True

    assert search.task_query_errors == 0
    assert [call["source"] for call in dispatched] == ["docs"]


def test_a_busy_but_empty_first_sample_is_looked_at_again(engine, db, dispatched):
    add_source(db, "docs")
    # first sample: zero documents but indexing. That isn't a decision, so look again.
    search = FakeSearch(documents=0, indexing_for=1)

    assert service(engine, search).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["docs"]


def test_an_interrupted_rebuild_resumes_with_the_sources_that_were_left(engine, db, dispatched):
    add_source(db, "docs")
    add_source(db, "photos")
    add_source(db, "music")
    db.add(AppSetting(key=STATE_KEY, value=json.dumps(
        {"started_at": "2026-10-07T00:00:00+00:00", "total": 3, "pending": ["photos", "music"]}
    )))
    db.commit()
    assert rebuild_status(db) == {
        "state": "running",
        "total_sources": 3,
        "completed_sources": 1,
        "waiting_sources": 0,
        "started_at": "2026-10-07T00:00:00+00:00",
    }

    # the index isn't empty any more, since "docs" was already rebuilt
    assert service(engine, FakeSearch(documents=40)).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["photos", "music"]
    assert rebuild_status(db)["state"] == "idle"


def test_a_resumed_rebuild_waits_for_meilisearch_before_dispatching(engine, db, dispatched):
    add_source(db, "photos")
    db.add(AppSetting(key=STATE_KEY, value=json.dumps(
        {"started_at": "2026-10-07T00:00:00+00:00", "total": 2, "pending": ["photos"]}
    )))
    db.commit()

    assert service(engine, FakeSearch(documents=40, unreachable_for=2)).run_if_needed() is True

    # nothing was marked done while the engine was down
    assert [c["source"] for c in dispatched] == ["photos"]
    assert dispatched[0]["completed_before"] == 1


def test_a_replaced_index_with_an_upload_in_it_is_rebuilt(engine, db, dispatched):
    add_source(db, "docs")
    add_source(db, "photos")
    db.add(AppSetting(key=GENERATION_KEY, value="gen-1"))
    db.commit()

    # the volume was replaced and an agent upload already landed in the new index
    assert service(engine, FakeSearch(documents=1, generation="gen-2")).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["docs", "photos"]
    assert db.get(AppSetting, GENERATION_KEY).value == "gen-2"


def test_a_checkpoint_from_another_index_starts_a_full_pass(engine, db, dispatched):
    add_source(db, "docs")
    add_source(db, "photos")
    db.add(AppSetting(key=STATE_KEY, value=json.dumps({
        "started_at": "2026-10-07T00:00:00+00:00", "total": 2, "pending": ["photos"], "generation": "gen-1",
    })))
    db.commit()

    assert service(engine, FakeSearch(documents=0, generation="gen-2")).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["docs", "photos"]
    assert all(c["full"] for c in dispatched)


def test_a_checkpoint_from_the_same_index_resumes_where_it_left_off(engine, db, dispatched):
    add_source(db, "docs")
    add_source(db, "photos")
    add_source(db, "music")
    db.add(AppSetting(key=STATE_KEY, value=json.dumps({
        "started_at": "2026-10-07T00:00:00+00:00", "total": 3, "pending": ["photos", "music"],
        "generation": "gen-1",
    })))
    db.commit()

    assert service(engine, FakeSearch(documents=0, generation="gen-1")).run_if_needed() is True

    assert [c["source"] for c in dispatched] == ["photos", "music"]


def test_the_first_start_on_a_version_that_records_the_index_does_not_rebuild_a_populated_index(
    engine, db, dispatched
):
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=3, generation="gen-1")).run_if_needed() is False

    assert dispatched == []
    assert db.get(AppSetting, GENERATION_KEY).value == "gen-1"


def test_a_competing_writer_holding_the_lock_past_the_timeout_does_not_stop_the_rebuild(tmp_path, monkeypatch):
    path = tmp_path / "onesearch.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 0.1})
    Base.metadata.create_all(engine)
    setup = sessionmaker(bind=engine)()
    add_source(setup, "docs")
    add_source(setup, "photos")
    setup.close()

    competitor = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    released = threading.Event()
    dispatched_sources = []

    class CompetingWriterDispatcher:
        def __init__(self, db, search):
            pass

        async def dispatch(self, source_id, reason, full=False):
            dispatched_sources.append(source_id)
            if source_id == "docs" and dispatched_sources.count("docs") == 1:
                # hold the write lock for longer than the busy timeout, then let go
                competitor.execute("BEGIN IMMEDIATE")

                def release():
                    competitor.execute("COMMIT")
                    released.set()

                threading.Timer(0.5, release).start()

    monkeypatch.setattr(index_rebuild, "ScanDispatcher", CompetingWriterDispatcher)
    try:
        assert service(engine, FakeSearch(documents=0, generation="gen-1")).run_if_needed() is True
    finally:
        released.wait(5)
        competitor.close()

    assert released.is_set()
    assert set(dispatched_sources) == {"docs", "photos"}
    check = sessionmaker(bind=engine)()
    try:
        assert rebuild_status(check)["state"] == "idle"
        assert reindex_errors(check) == {}
    finally:
        check.close()


def test_one_source_failing_does_not_stop_the_rest(engine, db, dispatched):
    add_source(db, "explodes")
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True

    assert [c["source"] for c in dispatched][:2] == ["explodes", "docs"]
    assert rebuild_status(db)["state"] == "idle"


def test_a_source_that_fails_to_rebuild_keeps_its_error_for_the_status_page(engine, db, dispatched):
    add_source(db, "explodes")
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True

    db.expire_all()
    errors = reindex_errors(db)
    assert errors["explodes"]["message"] == "boom"
    assert "docs" not in errors


def test_a_failed_local_rebuild_requires_a_full_reindex_next_time(engine, db, dispatched):
    add_source(db, "explodes")
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True

    db.expire_all()
    assert needs_full_reindex(db, "explodes")
    assert not needs_full_reindex(db, "docs")


def test_rebuild_does_not_start_when_turned_off(monkeypatch, engine):
    started = []
    monkeypatch.setattr(IndexRebuildService, "start_in_background", lambda self: started.append(self))
    monkeypatch.setattr(settings, "index_auto_rebuild", False)

    assert start_index_rebuild_if_enabled(engine, FakeSearch()) is None
    assert started == []


def test_rebuild_starts_in_the_background_by_default(monkeypatch, engine):
    started = []
    monkeypatch.setattr(IndexRebuildService, "start_in_background", lambda self: started.append(self))
    monkeypatch.setattr(settings, "index_auto_rebuild", True)

    start_index_rebuild_if_enabled(engine, FakeSearch())

    assert len(started) == 1


def test_a_rebuild_interrupted_while_auto_rebuild_is_off_reads_as_idle_and_resumes_later(
    monkeypatch, engine, db, dispatched
):
    add_source(db, "docs")
    add_source(db, "photos")
    db.add(AppSetting(key=STATE_KEY, value=json.dumps(
        {"started_at": "2026-10-07T00:00:00+00:00", "total": 2, "pending": ["docs", "photos"]}
    )))
    db.commit()
    monkeypatch.setattr(settings, "index_auto_rebuild", False)

    # the banner must not claim a rebuild that nothing is running
    assert rebuild_status(db) == index_rebuild.IDLE

    # the checkpoint is kept, so turning it back on picks up where it stopped
    monkeypatch.setattr(settings, "index_auto_rebuild", True)
    assert rebuild_status(db)["state"] == "running"
    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True
    assert [c["source"] for c in dispatched] == ["docs", "photos"]


def test_status_endpoint_reports_progress_to_a_member(member_client, db_session):
    assert member_client.get("/api/index-rebuild").json()["state"] == "idle"

    db_session.add(AppSetting(key=STATE_KEY, value=json.dumps(
        {"started_at": "2026-10-07T00:00:00+00:00", "total": 4, "pending": ["a"], "waiting": []}
    )))
    db_session.commit()

    body = member_client.get("/api/index-rebuild").json()
    assert body == {
        "state": "running",
        "total_sources": 4,
        "completed_sources": 3,
        "waiting_sources": 0,
        "started_at": "2026-10-07T00:00:00+00:00",
    }


def test_status_endpoint_reports_progress_to_an_admin(client, db_session):
    db_session.add(AppSetting(key=STATE_KEY, value=json.dumps(
        {"started_at": "2026-10-07T00:00:00+00:00", "total": 2, "pending": ["a"], "waiting": ["b"]}
    )))
    db_session.commit()

    body = client.get("/api/index-rebuild").json()
    assert body["state"] == "running"
    assert (body["total_sources"], body["completed_sources"], body["waiting_sources"]) == (2, 0, 1)


def test_status_endpoint_needs_a_signed_in_user(client, db_session):
    client.headers.pop("Authorization")
    assert client.get("/api/index-rebuild").status_code == 401


class SimulatedRestartError(Exception):
    pass


class ScriptedService(IndexRebuildService):
    """Runs a callback where the real service would wait, so tests can play the agents."""

    def __init__(self, engine, search, on_pause):
        super().__init__(engine, search, poll_seconds=0)
        self.on_pause = on_pause

    def _pause(self):
        self.on_pause()


def fresh_status(engine):
    session = sessionmaker(bind=engine)()
    try:
        return rebuild_status(session)
    finally:
        session.close()


def add_agent(db, agent_id, status="online"):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(Agent(
        id=agent_id,
        name=agent_id,
        platform="linux",
        version="1",
        protocol_version=3,
        token_hash=f"hash-{agent_id}",
        allowed_roots='[{"root_id":"data","path":"/data"}]',
        status=status,
        approved_at=now,
        last_seen_at=now,
    ))
    db.commit()


def add_remote_source(db, source_id, agent_id):
    db.add(Source(
        id=source_id,
        name=source_id,
        root_path=f"/data/{source_id}",
        location_type="agent",
        agent_id=agent_id,
        processing_mode="on_agent",
    ))
    db.add(IndexedFile(source_id=source_id, path=f"/data/{source_id}/a.txt", status="success"))
    db.commit()


def enable_remote_agents(db, enabled=True):
    row = db.get(AppSetting, "remote_agents_enabled")
    if row is None:
        db.add(AppSetting(key="remote_agents_enabled", value="true" if enabled else "false"))
    else:
        row.value = "true" if enabled else "false"
    db.commit()


def pending_job(db, source_id):
    return db.scalar(select(AgentJob).where(AgentJob.source_id == source_id, AgentJob.status.in_(
        ("pending", "claimed", "running")
    )))


def finish_job(engine, source_id, status="completed"):
    """What the agent does when it's done: the job reaches a terminal state."""
    session = sessionmaker(bind=engine)()
    try:
        job = session.scalar(select(AgentJob).where(AgentJob.active_key == source_id))
        job.status = status
        job.active_key = None
        job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        session.commit()
    finally:
        session.close()


def job_status(engine, job_id):
    session = sessionmaker(bind=engine)()
    try:
        return session.get(AgentJob, job_id).status
    finally:
        session.close()


def test_an_offline_agent_source_waits_and_counts_done_when_its_full_reindex_finishes(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    seen = []

    def agent_comes_back():
        seen.append(fresh_status(engine))
        job = sessionmaker(bind=engine)().scalar(select(AgentJob))
        assert json.loads(job.payload)["full"] is True
        finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), agent_comes_back).run_if_needed() is True

    assert seen == [{
        "state": "waiting_for_agents",
        "total_sources": 1,
        "completed_sources": 0,
        "waiting_sources": 1,
        "started_at": seen[0]["started_at"],
    }]
    assert fresh_status(engine) == index_rebuild.IDLE


def test_the_rebuild_moves_on_past_a_waiting_source_and_waits_for_every_remote_job(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_agent(db, "agent-2", status="online")
    add_remote_source(db, "photos", "agent-1")
    add_remote_source(db, "music", "agent-2")
    enable_remote_agents(db)
    counts = []

    def pause():
        counts.append((rebuild_status(db)["completed_sources"], rebuild_status(db)["waiting_sources"]))
        if len(counts) == 1:
            # the online agent is quick, the offline one is still away
            finish_job(engine, "music")
        elif len(counts) == 2:
            finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    # both were queued up front, neither counts as done until its job finishes
    assert counts == [(0, 2), (1, 1)]
    assert fresh_status(engine) == index_rebuild.IDLE


def test_remote_agents_turned_off_waits_and_queues_once_they_are_back_on(engine, db):
    add_agent(db, "agent-1")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db, enabled=False)
    seen = []

    def pause():
        seen.append(fresh_status(engine)["waiting_sources"])
        if len(seen) == 1:
            enable_remote_agents(db)
        else:
            assert pending_job(db, "photos") is not None
            finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert seen == [1, 1]
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_revoked_agent_drops_its_source_from_waiting(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    queued = []

    def pause():
        agent = db.get(Agent, "agent-1")
        queued.append(pending_job(db, "photos").id)
        agent.status = "revoked"
        db.commit()

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert fresh_status(engine) == index_rebuild.IDLE
    assert job_status(engine, queued[0]) == "cancelled"
    session = sessionmaker(bind=engine)()
    try:
        assert "revoked" in reindex_errors(session)["photos"]["message"]
    finally:
        session.close()


def test_a_disabled_agent_keeps_its_source_waiting_until_it_is_approved_again(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    seen, queued = [], []

    def pause():
        seen.append(fresh_status(engine)["waiting_sources"])
        if len(seen) == 1:
            queued.append(pending_job(db, "photos").id)
            db.get(Agent, "agent-1").status = "disabled"
            db.commit()
        elif len(seen) == 2:
            assert pending_job(db, "photos") is None
            assert job_status(engine, queued[0]) == "cancelled"
            # approval puts a disabled agent back to offline
            db.get(Agent, "agent-1").status = "offline"
            db.commit()
        else:
            assert pending_job(db, "photos") is not None
            finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert seen == [1, 1, 1]
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_completed_full_reindex_keeps_the_error_its_scan_recorded(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)

    def pause():
        session = sessionmaker(bind=engine)()
        try:
            record_reindex_error(session, "photos", RuntimeError("1 file failed during the full reindex"))
        finally:
            session.close()
        finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    session = sessionmaker(bind=engine)()
    try:
        assert reindex_errors(session)["photos"]["message"] == "1 file failed during the full reindex"
    finally:
        session.close()


def test_a_deleted_source_drops_out_of_waiting(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)

    def pause():
        session = sessionmaker(bind=engine)()
        source = session.get(Source, "photos")
        session.delete(source)
        session.commit()
        session.close()

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_failed_full_reindex_leaves_the_waiting_list_with_its_error_recorded(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    add_remote_source(db, "music", "agent-1")
    enable_remote_agents(db)
    db.commit()

    def pause():
        session = sessionmaker(bind=engine)()
        job = session.scalar(select(AgentJob).where(AgentJob.active_key == "photos"))
        job.status = "failed"
        job.error = "agent could not read the share"
        job.active_key = None
        job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        session.commit()
        session.close()
        if pending_job(db, "music") is not None:
            finish_job(engine, "music")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert fresh_status(engine) == index_rebuild.IDLE
    db.expire_all()
    errors = reindex_errors(db)
    assert "agent could not read the share" in errors["photos"]["message"]
    assert "music" not in errors


def test_a_cancelled_full_reindex_is_recorded_as_an_error(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)

    def pause():
        finish_job(engine, "photos", status="cancelled")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    db.expire_all()
    assert "photos" in reindex_errors(db)
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_remote_source_that_cannot_be_queued_is_recorded_and_the_rest_still_run(engine, db, monkeypatch):
    add_agent(db, "agent-1", status="online")
    add_remote_source(db, "broken", "agent-1")
    add_source(db, "docs")
    enable_remote_agents(db)

    class ExplodingDispatcher:
        def __init__(self, db, search):
            self.db = db

        async def dispatch(self, source_id, reason, full=False):
            if source_id == "broken":
                raise RuntimeError("agent queue is corrupt")
            return None

    monkeypatch.setattr(index_rebuild, "ScanDispatcher", ExplodingDispatcher)

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True

    db.expire_all()
    assert "agent queue is corrupt" in reindex_errors(db)["broken"]["message"]
    assert "docs" not in reindex_errors(db)
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_full_job_that_was_already_active_does_not_count_for_the_rebuild(engine, db):
    # the job was queued before the index was lost, so its batches may be gone
    add_agent(db, "agent-1", status="online")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    db.add(AgentJob(
        id="pre-loss",
        agent_id="agent-1",
        source_id="photos",
        kind="scan",
        reason="manual",
        status="running",
        processing_mode="on_agent",
        active_key="photos",
        payload=json.dumps({"full": True}),
        checkpoint="{}",
    ))
    db.commit()
    seen = []

    def pause():
        session = sessionmaker(bind=engine)()
        active = session.scalar(select(AgentJob).where(AgentJob.active_key == "photos"))
        seen.append((active.id, active.status))
        session.close()
        if len(seen) == 1:
            # the old job finishes, but the rebuild still needs a fresh full scan
            finish_job(engine, "photos")
            assert fresh_status(engine)["waiting_sources"] == 1
        else:
            finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert seen[0] == ("pre-loss", "running")
    assert seen[1][0] != "pre-loss"
    assert seen[1][1] == "pending"
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_scheduled_scan_already_queued_gets_a_full_reindex_after_it(engine, db):
    # the scheduled job is coalesced into the one already queued, so the full
    # reindex has to be queued again once that scan is done
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    db.add(AgentJob(
        id="scheduled",
        agent_id="agent-1",
        source_id="photos",
        kind="scan",
        reason="schedule",
        status="pending",
        processing_mode="on_agent",
        active_key="photos",
        payload=json.dumps({"full": False}),
        checkpoint="{}",
    ))
    db.commit()
    full_jobs = []

    def pause():
        # first the scheduled scan, then the full reindex that replaces it
        finish_job(engine, "photos")
        full_jobs.append(True)

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert len(full_jobs) == 2
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_restart_while_waiting_picks_the_wait_back_up(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)

    def crash():
        raise SimulatedRestartError()

    with pytest.raises(SimulatedRestartError):
        ScriptedService(engine, FakeSearch(documents=0), crash).run_if_needed()
    assert fresh_status(engine)["waiting_sources"] == 1

    # the new process finds the state, doesn't start over, and waits for the same job
    seen = []

    def agent_comes_back():
        seen.append(fresh_status(engine)["waiting_sources"])
        finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), agent_comes_back).run_if_needed() is True
    assert seen == [1]
    assert fresh_status(engine) == index_rebuild.IDLE


def test_a_rebuild_only_waiting_on_offline_agents_is_waiting_for_agents(engine, db, member_client, db_session):
    add_agent(db_session, "agent-1", status="offline")
    add_remote_source(db_session, "photos", "agent-1")
    enable_remote_agents(db_session)
    db_session.add(AppSetting(key=STATE_KEY, value=json.dumps({
        "started_at": "2026-10-07T00:00:00+00:00", "total": 1, "pending": [],
        "waiting": [{"source_id": "photos", "agent_id": "agent-1", "job_id": None}],
    })))
    db_session.commit()

    body = member_client.get("/api/index-rebuild").json()
    assert body["state"] == "waiting_for_agents"
    assert body["waiting_sources"] == 1


def test_an_online_agent_working_its_job_keeps_the_rebuild_running(engine, db):
    add_agent(db, "agent-1", status="online")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    seen = []

    def pause():
        seen.append(fresh_status(engine)["state"])
        finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert seen == ["running"]


def test_an_agent_coming_back_switches_the_rebuild_back_to_running(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)
    seen = []

    def pause():
        seen.append(fresh_status(engine)["state"])
        if len(seen) == 1:
            agent = sessionmaker(bind=engine)()
            row = agent.get(Agent, "agent-1")
            row.status = "online"
            row.last_seen_at = datetime.now(timezone.utc).replace(tzinfo=None)
            agent.commit()
            agent.close()
        else:
            finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert seen == ["waiting_for_agents", "running"]


def test_turning_remote_agents_off_is_waiting_for_agents(engine, db):
    add_agent(db, "agent-1", status="online")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db, enabled=False)
    seen = []

    def pause():
        seen.append(fresh_status(engine)["state"])
        if len(seen) == 1:
            enable_remote_agents(db)
        else:
            finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert seen == ["waiting_for_agents", "running"]


def test_admin_status_lists_sources_waiting_on_an_offline_agent(client, db_session):
    add_agent(db_session, "agent-1", status="offline")
    add_remote_source(db_session, "photos", "agent-1")
    enable_remote_agents(db_session)
    db_session.add(AppSetting(key=STATE_KEY, value=json.dumps({
        "started_at": "2026-10-07T00:00:00+00:00", "total": 1, "pending": [],
        "waiting": [{"source_id": "photos", "agent_id": "agent-1", "job_id": None}],
    })))
    db_session.commit()

    body = client.get("/api/status").json()
    assert body["waiting_for_agents"] == [{
        "source_id": "photos",
        "source_name": "photos",
        "agent_id": "agent-1",
        "agent_name": "agent-1",
    }]


def test_admin_status_list_is_empty_while_the_rebuild_is_still_running(client, db_session):
    add_agent(db_session, "agent-1", status="online")
    add_remote_source(db_session, "photos", "agent-1")
    enable_remote_agents(db_session)
    db_session.add(AppSetting(key=STATE_KEY, value=json.dumps({
        "started_at": "2026-10-07T00:00:00+00:00", "total": 2, "pending": ["docs"],
        "waiting": [{"source_id": "photos", "agent_id": "agent-1", "job_id": None}],
    })))
    db_session.commit()

    assert client.get("/api/status").json()["waiting_for_agents"] == []


def test_admin_status_list_is_empty_once_the_source_finishes(client, db_session):
    # the client reads the same database the rebuild writes to, so use its engine
    engine = db_session.get_bind()
    add_agent(db_session, "agent-1", status="offline")
    add_remote_source(db_session, "photos", "agent-1")
    enable_remote_agents(db_session)
    seen = []

    def pause():
        seen.append(client.get("/api/status").json()["waiting_for_agents"])
        finish_job(engine, "photos")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

    assert len(seen[0]) == 1
    assert client.get("/api/status").json()["waiting_for_agents"] == []


def test_admin_status_shows_a_failed_in_place_upgrade(client, monkeypatch):
    monkeypatch.setattr("app.api.status.meili_service", FakeSearch(upgrade_failed=True))

    body = client.get("/api/status").json()

    assert body["index_upgrade_failure"]["task_uid"] == 7
    assert "upgrade broke" in body["index_upgrade_failure"]["message"]
    assert body["index_upgrade_failure"]["action"]


def test_admin_status_has_no_upgrade_failure_when_the_upgrade_is_fine(client, monkeypatch):
    monkeypatch.setattr("app.api.status.meili_service", FakeSearch(documents=3))

    assert client.get("/api/status").json()["index_upgrade_failure"] is None


def test_member_cannot_read_the_admin_waiting_list(member_client, db_session):
    assert member_client.get("/api/status").status_code == 403
