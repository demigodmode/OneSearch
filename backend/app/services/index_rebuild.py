# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""
Rebuilds the search index when it has gone missing.

The index only holds what was extracted from the user's files, so losing it is
recoverable: reindex every source. That happens when a Meilisearch upgrade had to
discard the old index, and also if the index volume is lost or replaced. Progress
is kept in the database so a restart picks up where it stopped.
"""
import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import settings
from ..models import AppSetting, IndexedFile, Source
from .scan_dispatcher import AgentUnavailableError, RemoteAgentsDisabledError, ScanDispatcher
from .scheduler import get_source_lock

logger = logging.getLogger(__name__)

STATE_KEY = "index_rebuild_state"
IDLE = {
    "state": "idle",
    "total_sources": 0,
    "completed_sources": 0,
    "waiting_sources": 0,
    "started_at": None,
}


def _load_state(db: Session) -> dict[str, Any] | None:
    row = db.get(AppSetting, STATE_KEY)
    if row is None:
        return None
    try:
        state = json.loads(row.value)
    except ValueError:
        return None
    if not isinstance(state, dict) or not isinstance(state.get("pending"), list):
        return None
    state.setdefault("waiting", [])
    return state


def _save_state(db: Session, state: dict[str, Any] | None) -> None:
    row = db.get(AppSetting, STATE_KEY)
    if state is None:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(AppSetting(key=STATE_KEY, value=json.dumps(state)))
    else:
        row.value = json.dumps(state)
    db.commit()


def has_indexed_files(db: Session) -> bool:
    count = db.scalar(select(func.count()).select_from(IndexedFile).where(IndexedFile.status == "success"))
    return bool(count)


def index_is_empty(health: dict[str, Any]) -> bool:
    return health.get("document_count", 0) == 0 and not health.get("is_indexing", False)


async def index_empty_without_rebuild(db: Session, search_service) -> bool:
    """For the admin Status page: the index is empty and nothing will rebuild it."""
    if settings.index_auto_rebuild:
        return False
    # off the event loop: a stalled Meilisearch would otherwise hold up every request
    health = await asyncio.to_thread(search_service.health_check)
    # without an index set up the counts are zeros, which doesn't mean empty
    if health.get("status") != "available" or search_service.index is None:
        return False
    return index_is_empty(health) and has_indexed_files(db)


def rebuild_status(db: Session) -> dict[str, Any]:
    """What the UI needs to show a banner while the index is being rebuilt."""
    state = _load_state(db)
    if state is None:
        return dict(IDLE)
    total = int(state.get("total", len(state["pending"]) + len(state["waiting"])))
    waiting = len(state["waiting"])
    return {
        "state": "running",
        "total_sources": total,
        "completed_sources": max(0, total - len(state["pending"]) - waiting),
        "waiting_sources": waiting,
        "started_at": state.get("started_at"),
    }


class IndexRebuildService:
    def __init__(self, engine, search_service, *, poll_seconds: float = 5.0, wait_seconds: float = 600.0):
        self._session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        self._search = search_service
        self._poll_seconds = poll_seconds
        self._wait_seconds = wait_seconds
        self._thread: threading.Thread | None = None

    def start_in_background(self) -> None:
        self._thread = threading.Thread(target=self._guarded_run, name="index-rebuild", daemon=True)
        self._thread.start()

    def _guarded_run(self) -> None:
        try:
            self.run_if_needed()
        except Exception:
            logger.exception("Index rebuild check failed")

    def run_if_needed(self) -> bool:
        """Resume an unfinished rebuild, or start one if the index is empty. True if it ran."""
        db = self._session_factory()
        try:
            # Nothing may be judged or dispatched until Meilisearch is up and not upgrading,
            # otherwise a resumed rebuild would mark every source done against a dead engine.
            health = self._wait_for_index()
            if health is None:
                logger.warning("Search index not reachable in time, skipping the rebuild check")
                return False

            state = _load_state(db)
            if state is None:
                if not index_is_empty(health) or not has_indexed_files(db):
                    return False
                source_ids = list(db.scalars(select(Source.id).order_by(Source.created_at)))
                if not source_ids:
                    return False
                state = {
                    "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "total": len(source_ids),
                    "pending": source_ids,
                    "waiting": [],
                }
                _save_state(db, state)
                logger.warning(
                    "The search index is empty but %d source(s) were indexed before. Rebuilding it.",
                    len(source_ids),
                )
            else:
                logger.info("Resuming search index rebuild, %d source(s) left", len(state["pending"]))

            while state["pending"]:
                source_id = state["pending"][0]
                self._reindex(db, source_id)
                state["pending"] = state["pending"][1:]
                _save_state(db, state)
            _save_state(db, None)
            logger.info("Search index rebuild finished")
            return True
        finally:
            db.close()

    def _wait_for_index(self) -> dict[str, Any] | None:
        """Health once Meilisearch is reachable and no in-place upgrade is running, or None."""
        deadline = time.monotonic() + self._wait_seconds
        while True:
            health = self._search.health_check()
            # Health can be "available" before the index is set up, and then the counts are
            # zeros. Only connect() sets the index, so wait for it before trusting the counts.
            if health.get("status") != "available" or self._search.index is None:
                # the backend can come up before Meilisearch does
                self._search.connect()
            elif not self._upgrade_running():
                return health
            if time.monotonic() >= deadline:
                return None
            time.sleep(self._poll_seconds)

    def _upgrade_running(self) -> bool:
        # During an in-place upgrade the index can look empty for a moment.
        try:
            tasks = self._search.client.get_tasks(
                {"types": ["upgradeDatabase"], "statuses": ["enqueued", "processing"]}
            )
        except Exception:
            return False
        results = tasks.get("results") if isinstance(tasks, dict) else getattr(tasks, "results", None)
        return bool(results)

    def _reindex(self, db: Session, source_id: str) -> None:
        source = db.get(Source, source_id)
        if source is None:
            return
        is_local = getattr(source, "location_type", "local") != "agent"
        lock = get_source_lock(source_id) if is_local else None
        if lock is not None:
            # blocking on purpose: a manual reindex already running is waited for
            lock.acquire()
        try:
            loop = asyncio.new_event_loop()
            try:
                # "schedule" lets an offline agent pick the job up when it comes back
                loop.run_until_complete(
                    ScanDispatcher(db, self._search).dispatch(source_id, "schedule", full=True)
                )
            finally:
                loop.close()
            if is_local:
                source.last_scan_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            logger.info("Rebuilt search index for source '%s'", source_id)
        except (RemoteAgentsDisabledError, AgentUnavailableError):
            db.rollback()
            logger.warning("Could not queue a rebuild for remote source '%s', its agent is unavailable", source_id)
        except Exception:
            db.rollback()
            logger.exception("Rebuilding source '%s' failed, moving on", source_id)
        finally:
            if lock is not None:
                lock.release()


def start_index_rebuild_if_enabled(engine, search_service) -> IndexRebuildService | None:
    if not settings.index_auto_rebuild:
        return None
    service = IndexRebuildService(engine, search_service)
    service.start_in_background()
    return service
