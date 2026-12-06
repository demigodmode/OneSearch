# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for rebuilding the search index when it has gone missing."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.models import Agent, AgentJob, AppSetting, Base, IndexedFile, Source
from app.services import index_rebuild
from app.services.reindex_errors import reindex_errors
from app.services.index_rebuild import (
    STATE_KEY,
    IndexRebuildService,
    rebuild_status,
    start_index_rebuild_if_enabled,
)
from app.services.scheduler import get_source_lock


class FakeSearch:
    def __init__(self, documents=0, upgrading_for=0, unreachable_for=0, connected=True):
        self.documents = documents
        self.upgrading_for = upgrading_for
        self.unreachable_for = unreachable_for
        self.index = object() if connected else None
        self.client = SimpleNamespace(get_tasks=self._get_tasks)

    def _get_tasks(self, params):
        assert params["types"] == ["upgradeDatabase"]
        if self.upgrading_for > 0:
            self.upgrading_for -= 1
            return {"results": [{"status": "processing"}]}
        return {"results": []}

    def health_check(self):
        if self.unreachable_for > 0:
            self.unreachable_for -= 1
            return {"status": "error", "error": "Meilisearch health check failed"}
        # like the real service: counts only come back once the index is set up
        documents = self.documents if self.index is not None else 0
        return {"status": "available", "document_count": documents, "is_indexing": False}

    def connect(self):
        self.index = object()
        return True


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
                "lock_held": get_source_lock(source_id).locked(),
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
    return IndexRebuildService(engine, search, poll_seconds=0, wait_seconds=1, **kwargs)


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
    assert get_source_lock("docs").locked() is False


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


def test_it_gives_up_when_meilisearch_never_comes_up(engine, db, dispatched):
    add_source(db, "docs")

    assert service(engine, FakeSearch(unreachable_for=float("inf"))).run_if_needed() is False
    assert dispatched == []
    assert rebuild_status(db) == index_rebuild.IDLE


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
        super().__init__(engine, search, poll_seconds=0, wait_seconds=1)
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


def test_a_failed_full_reindex_also_leaves_the_waiting_list(engine, db):
    add_agent(db, "agent-1", status="offline")
    add_remote_source(db, "photos", "agent-1")
    enable_remote_agents(db)

    def pause():
        finish_job(engine, "photos", status="failed")

    assert ScriptedService(engine, FakeSearch(documents=0), pause).run_if_needed() is True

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


def test_member_cannot_read_the_admin_waiting_list(member_client, db_session):
    assert member_client.get("/api/status").status_code == 403
