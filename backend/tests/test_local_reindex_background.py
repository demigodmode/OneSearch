"""A local reindex started from the API runs in the background and answers 202 straight away."""

import logging
import threading
import time

import pytest
from sqlalchemy.orm import Session

from app.api import sources
from app.models import AuditEvent, Source
from app.services.reindex_errors import record_reindex_error, reindex_errors
from app.services.scheduler import get_source_lock, source_lock_held


class FakeStats:
    successful = failed = skipped = 0
    needs_full_reindex = False

    def to_dict(self) -> dict[str, int]:
        return {"successful": 0, "failed": 0, "skipped": 0}


class FakeDispatcher:
    """Records dispatches. Each one waits for the test to let it finish, so the
    request can be checked while the reindex is still running."""

    calls: list[dict] = []
    release = threading.Event()
    error: Exception | None = None
    stats = FakeStats

    def __init__(self, *args, **kwargs):
        pass

    async def dispatch(self, source_id, reason, full=False):
        FakeDispatcher.calls.append({"source_id": source_id, "reason": reason, "full": full})
        FakeDispatcher.release.wait(timeout=5)
        if FakeDispatcher.error is not None:
            raise FakeDispatcher.error
        return FakeDispatcher.stats()


@pytest.fixture
def dispatcher(monkeypatch):
    FakeDispatcher.calls = []
    FakeDispatcher.release = threading.Event()
    FakeDispatcher.error = None
    monkeypatch.setattr(sources, "ScanDispatcher", FakeDispatcher)
    return FakeDispatcher


@pytest.fixture
def source_dir(tmp_path) -> str:
    (tmp_path / "notes.txt").write_text("hello")
    return str(tmp_path)


@pytest.fixture
def local_source(db_session: Session, source_dir: str) -> Source:
    source = Source(
        id="docs", name="Docs", root_path=source_dir, include_patterns="[]", exclude_patterns="[]"
    )
    db_session.add(source)
    db_session.commit()
    return source


def wait_until_unlocked(source_id: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while source_lock_held(source_id):
        if time.monotonic() > deadline:
            pytest.fail("background reindex did not release the source lock")
        time.sleep(0.01)


def test_reindex_returns_202_before_the_work_finishes(client, local_source, dispatcher):
    response = client.post(f"/api/sources/{local_source.id}/reindex")

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "running"
    assert body["message"] == "Reindex started for source 'docs'"
    assert body["full"] is False
    # the dispatch is still parked on the event, so the work was not done in the request
    assert source_lock_held("docs")

    dispatcher.release.set()
    wait_until_unlocked("docs")
    assert dispatcher.calls == [{"source_id": "docs", "reason": "manual", "full": False}]


def test_full_run_with_rejected_files_keeps_the_reindex_error(
    client, local_source, dispatcher, db_session, monkeypatch
):
    class IncompleteStats(FakeStats):
        needs_full_reindex = True

    monkeypatch.setattr(dispatcher, "stats", IncompleteStats)
    record_reindex_error(db_session, local_source.id, RuntimeError("earlier rebuild failed"))
    dispatcher.release.set()

    response = client.post(f"/api/sources/{local_source.id}/reindex?full=true")
    assert response.status_code == 202, response.text
    wait_until_unlocked("docs")

    db_session.rollback()
    assert "docs" in reindex_errors(db_session)


def test_full_reindex_passes_the_flag_to_the_background_run(client, local_source, dispatcher):
    dispatcher.release.set()

    response = client.post(f"/api/sources/{local_source.id}/reindex?full=true")

    assert response.status_code == 202
    assert response.json()["full"] is True
    wait_until_unlocked("docs")
    assert dispatcher.calls[0]["full"] is True


def test_reindex_is_refused_while_the_source_is_indexing(client, local_source, dispatcher):
    lock = get_source_lock("docs")
    assert lock.acquire(blocking=False)
    try:
        response = client.post(f"/api/sources/{local_source.id}/reindex")
    finally:
        lock.release()

    assert response.status_code == 409
    assert response.json()["detail"] == "Indexing already in progress for source 'docs'"
    assert dispatcher.calls == []


def test_background_run_releases_the_lock_when_it_finishes(client, db_session, local_source, dispatcher):
    dispatcher.release.set()
    before = db_session.get(Source, "docs").last_scan_at

    assert client.post("/api/sources/docs/reindex").status_code == 202
    wait_until_unlocked("docs")

    db_session.expire_all()
    after = db_session.get(Source, "docs").last_scan_at
    assert after is not None and after != before


def test_background_run_releases_the_lock_and_logs_when_it_raises(
    client, db_session, local_source, dispatcher, caplog
):
    dispatcher.release.set()
    dispatcher.error = RuntimeError("share went away")

    with caplog.at_level(logging.ERROR, logger="app.api.sources"):
        assert client.post("/api/sources/docs/reindex").status_code == 202
        wait_until_unlocked("docs")

    assert any(
        "Reindexing failed for source 'docs'" in record.getMessage() and record.exc_info
        for record in caplog.records
    )
    db_session.expire_all()
    assert db_session.get(Source, "docs").last_scan_at is None

    # the lock is free again, so the next reindex is accepted
    dispatcher.error = None
    assert client.post("/api/sources/docs/reindex").status_code == 202
    wait_until_unlocked("docs")
    assert len(dispatcher.calls) == 2


def test_reindex_audit_entry_is_still_written(client, db_session, local_source, dispatcher):
    dispatcher.release.set()

    assert client.post("/api/sources/docs/reindex?full=true").status_code == 202

    events = db_session.query(AuditEvent).filter_by(action="source.reindexed").all()
    assert len(events) == 1
    assert events[0].detail_dict == {"full": True}


def test_status_shows_a_local_source_as_indexing_while_it_runs(client, local_source, dispatcher):
    assert client.post("/api/sources/docs/reindex").status_code == 202

    try:
        row = next(s for s in client.get("/api/status").json()["sources"] if s["source_id"] == "docs")
        assert row["indexing"] is True
    finally:
        dispatcher.release.set()
    wait_until_unlocked("docs")

    row = next(s for s in client.get("/api/status").json()["sources"] if s["source_id"] == "docs")
    assert row["indexing"] is False


def status_of(client, source_id):
    sources_ = client.get("/api/status").json()["sources"]
    return next(s for s in sources_ if s["source_id"] == source_id)


def test_a_failed_background_reindex_shows_on_status_until_the_next_one_works(
    client, local_source, dispatcher
):
    dispatcher.release.set()
    assert status_of(client, "docs")["last_reindex_error"] is None

    dispatcher.error = FileNotFoundError("Root path does not exist: /data/gone")
    assert client.post("/api/sources/docs/reindex").status_code == 202
    wait_until_unlocked("docs")

    error = status_of(client, "docs")["last_reindex_error"]
    assert error["message"] == "Root path does not exist: /data/gone"
    assert error["at"]

    dispatcher.error = None
    assert client.post("/api/sources/docs/reindex").status_code == 202
    wait_until_unlocked("docs")

    assert status_of(client, "docs")["last_reindex_error"] is None


def test_a_failed_scheduled_scan_shows_on_status_until_the_next_one_works(
    client, db_session, local_source, monkeypatch
):
    from datetime import datetime, timezone
    from unittest.mock import Mock

    from app.services import scheduler as scheduler_module
    from app.services.scheduler import SchedulerService

    FakeDispatcher.calls = []
    FakeDispatcher.release = threading.Event()
    FakeDispatcher.release.set()
    FakeDispatcher.error = FileNotFoundError("Root path does not exist: /data/gone")
    monkeypatch.setattr(scheduler_module, "ScanDispatcher", FakeDispatcher)

    svc = SchedulerService(db_session.get_bind())
    svc._session_factory = Mock(return_value=db_session)
    svc.scheduler = Mock()
    svc.scheduler.get_job.return_value = Mock(next_run_time=datetime.now(timezone.utc))

    with pytest.raises(FileNotFoundError):
        svc._run_indexing_job("docs")
    assert status_of(client, "docs")["last_reindex_error"]["message"] == (
        "Root path does not exist: /data/gone"
    )

    FakeDispatcher.error = None
    svc._run_indexing_job("docs")
    assert status_of(client, "docs")["last_reindex_error"] is None


def test_deleting_a_source_forgets_its_reindex_error(client, db_session, local_source, dispatcher, monkeypatch):
    from app.services import source_cleanup
    from app.services.reindex_errors import reindex_errors

    async def fake_purge(source, db, scheduler=None):
        db.delete(source)
        db.commit()

    monkeypatch.setattr(source_cleanup, "purge_source", fake_purge)
    dispatcher.release.set()
    dispatcher.error = RuntimeError("share went away")
    assert client.post("/api/sources/docs/reindex").status_code == 202
    wait_until_unlocked("docs")
    db_session.expire_all()
    assert "docs" in reindex_errors(db_session)

    assert client.delete("/api/sources/docs").status_code == 204

    db_session.expire_all()
    assert "docs" not in reindex_errors(db_session)


def test_deleting_a_source_is_refused_while_it_is_indexing(client, db_session, local_source, monkeypatch):
    from app.services import source_cleanup

    purged = []

    async def fake_purge(source, db, scheduler=None):
        purged.append(source.id)

    monkeypatch.setattr(source_cleanup, "purge_source", fake_purge)
    lock = get_source_lock("docs")
    assert lock.acquire(blocking=False)
    try:
        response = client.delete("/api/sources/docs")
    finally:
        lock.release()

    assert response.status_code == 409
    assert response.json()["detail"] == "Indexing in progress for source 'docs'. Try again when it finishes."
    assert purged == []
    db_session.expire_all()
    assert db_session.get(Source, "docs") is not None


def test_source_status_shows_the_indexing_flag_and_the_last_failure(client, local_source, dispatcher):
    dispatcher.release.clear()
    assert client.post("/api/sources/docs/reindex").status_code == 202
    try:
        body = client.get("/api/status/docs").json()
        assert body["indexing"] is True
        assert body["last_reindex_error"] is None
    finally:
        dispatcher.release.set()
    wait_until_unlocked("docs")

    dispatcher.error = FileNotFoundError("Root path does not exist: /data/gone")
    assert client.post("/api/sources/docs/reindex").status_code == 202
    wait_until_unlocked("docs")

    body = client.get("/api/status/docs").json()
    assert body["indexing"] is False
    assert body["last_reindex_error"]["message"] == "Root path does not exist: /data/gone"
