# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for rebuilding the search index when it has gone missing."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.models import AppSetting, Base, IndexedFile, Source
from app.services import index_rebuild
from app.services.index_rebuild import (
    STATE_KEY,
    IndexRebuildService,
    rebuild_status,
    start_index_rebuild_if_enabled,
)
from app.services.scan_dispatcher import AgentUnavailableError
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
            if source_id == "offline-agent":
                raise AgentUnavailableError()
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


def test_an_offline_agent_source_is_logged_and_the_rebuild_moves_on(engine, db, dispatched):
    add_source(db, "offline-agent", location_type="agent")
    add_source(db, "docs")

    assert service(engine, FakeSearch(documents=0)).run_if_needed() is True

    assert [c["source"] for c in dispatched][:2] == ["offline-agent", "docs"]
    assert dispatched[0]["lock_held"] is False
    assert rebuild_status(db)["state"] == "idle"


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
