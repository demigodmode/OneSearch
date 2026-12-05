"""A local reindex started from the API runs in the background and answers 202 straight away."""

import logging
import threading
import time

import pytest
from sqlalchemy.orm import Session

from app.api import sources
from app.models import AuditEvent, Source
from app.services.scheduler import get_source_lock


class FakeStats:
    successful = failed = skipped = 0

    def to_dict(self) -> dict[str, int]:
        return {"successful": 0, "failed": 0, "skipped": 0}


class FakeDispatcher:
    """Records dispatches. Each one waits for the test to let it finish, so the
    request can be checked while the reindex is still running."""

    calls: list[dict] = []
    release = threading.Event()
    error: Exception | None = None

    def __init__(self, *args, **kwargs):
        pass

    async def dispatch(self, source_id, reason, full=False):
        FakeDispatcher.calls.append({"source_id": source_id, "reason": reason, "full": full})
        FakeDispatcher.release.wait(timeout=5)
        if FakeDispatcher.error is not None:
            raise FakeDispatcher.error
        return FakeStats()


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
    while get_source_lock(source_id).locked():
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
    assert get_source_lock("docs").locked()

    dispatcher.release.set()
    wait_until_unlocked("docs")
    assert dispatcher.calls == [{"source_id": "docs", "reason": "manual", "full": False}]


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
