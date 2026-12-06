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
from ..models import Agent, AgentJob, AppSetting, IndexedFile, Source
from .agent_auth import effective_agent_status
from .agent_jobs import AgentJobService
from .app_settings import AppSettingsService
from .scan_dispatcher import AgentUnavailableError, RemoteAgentsDisabledError, ScanDispatcher
from .reindex_errors import clear_reindex_error, record_reindex_error
from .scheduler import get_source_lock

logger = logging.getLogger(__name__)

STATE_KEY = "index_rebuild_state"
TERMINAL_JOB_STATUSES = ("completed", "failed", "cancelled")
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


def _only_waiting_on_offline_agents(db: Session, state: dict[str, Any]) -> bool:
    """Nothing left to dispatch, and no waiting source's agent is online to work its job."""
    if state["pending"] or not state["waiting"]:
        return False
    remote_enabled = AppSettingsService(db).get_settings().remote_agents_enabled
    for entry in state["waiting"]:
        agent = db.get(Agent, entry["agent_id"]) if entry["agent_id"] else None
        if effective_agent_status(agent, remote_agents_enabled=remote_enabled) == "online":
            return False
    return True


def rebuild_status(db: Session) -> dict[str, Any]:
    """What the UI needs to show a banner while the index is being rebuilt."""
    state = _load_state(db)
    if state is None:
        return dict(IDLE)
    total = int(state.get("total", len(state["pending"]) + len(state["waiting"])))
    waiting = len(state["waiting"])
    return {
        "state": "waiting_for_agents" if _only_waiting_on_offline_agents(db, state) else "running",
        "total_sources": total,
        "completed_sources": max(0, total - len(state["pending"]) - waiting),
        "waiting_sources": waiting,
        "started_at": state.get("started_at"),
    }


def sources_waiting_for_agents(db: Session) -> list[dict[str, Any]]:
    """For the admin Status page: the sources a rebuild is holding until their agent is back."""
    state = _load_state(db)
    if state is None or not _only_waiting_on_offline_agents(db, state):
        return []
    waiting = []
    for entry in state["waiting"]:
        source = db.get(Source, entry["source_id"])
        if source is None:
            continue
        agent = db.get(Agent, entry["agent_id"]) if entry["agent_id"] else None
        waiting.append({
            "source_id": source.id,
            "source_name": source.name,
            "agent_id": entry["agent_id"],
            "agent_name": agent.name if agent else None,
        })
    return waiting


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

            # A waiting source counts as done only once its full reindex finishes, so the
            # loop keeps going until nothing is pending and nothing is waiting.
            while state["pending"] or state["waiting"]:
                if state["pending"]:
                    source_id = state["pending"][0]
                    waiting = self._reindex(db, source_id)
                    state["pending"] = state["pending"][1:]
                    if waiting is not None:
                        state["waiting"].append(waiting)
                    _save_state(db, state)
                self._check_waiting(db, state)
                _save_state(db, state)
                if not state["pending"] and state["waiting"]:
                    self._pause()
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

    def _pause(self) -> None:
        time.sleep(self._poll_seconds)

    def _dispatch(self, db: Session, source_id: str):
        loop = asyncio.new_event_loop()
        try:
            # "schedule" lets an offline agent pick the job up when it comes back
            return loop.run_until_complete(
                ScanDispatcher(db, self._search).dispatch(source_id, "schedule", full=True)
            )
        finally:
            loop.close()

    def _reindex(self, db: Session, source_id: str) -> dict[str, Any] | None:
        """Reindex one source. Returns a waiting entry if the source has to wait for its agent."""
        source = db.get(Source, source_id)
        if source is None:
            return None
        if getattr(source, "location_type", "local") == "agent":
            return self._queue_remote(db, source_id, source.agent_id)

        # blocking on purpose: a manual reindex already running is waited for
        lock = get_source_lock(source_id)
        lock.acquire()
        try:
            self._dispatch(db, source_id)
            source.last_scan_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            clear_reindex_error(db, source_id)
            logger.info("Rebuilt search index for source '%s'", source_id)
        except Exception as error:
            db.rollback()
            logger.exception("Rebuilding source '%s' failed, moving on", source_id)
            record_reindex_error(db, source_id, error)
        finally:
            lock.release()
        return None

    def _queue_remote(self, db: Session, source_id: str, agent_id: str | None) -> dict[str, Any] | None:
        try:
            job = self._dispatch(db, source_id)
            db.commit()
        except (RemoteAgentsDisabledError, AgentUnavailableError) as error:
            db.rollback()
            logger.warning("Remote source '%s' waits for its agent (%s)", source_id, type(error).__name__)
            return {"source_id": source_id, "agent_id": agent_id, "job_id": None}
        except Exception:
            db.rollback()
            logger.exception("Queueing a rebuild for remote source '%s' failed, moving on", source_id)
            return None
        return {"source_id": source_id, "agent_id": agent_id, "job_id": job.id}

    def _check_waiting(self, db: Session, state: dict[str, Any]) -> None:
        """Drop waiting sources that are finished or can't finish, retry the ones without a job."""
        db.expire_all()
        kept = []
        for entry in state["waiting"]:
            updated = self._advance_waiting(db, entry)
            if updated is not None:
                kept.append(updated)
        state["waiting"] = kept

    def _advance_waiting(self, db: Session, entry: dict[str, Any]) -> dict[str, Any] | None:
        """The entry as it should be kept, or None when it leaves the waiting list."""
        source = db.get(Source, entry["source_id"])
        if source is None or source.location_type != "agent" or source.agent_id != entry["agent_id"]:
            # deleted, or moved off the agent it was queued for
            self._cancel_pending_job(db, entry["job_id"])
            return None
        agent = db.get(Agent, source.agent_id)
        if agent is None or agent.status in ("revoked", "disabled"):
            self._cancel_pending_job(db, entry["job_id"])
            logger.warning("Dropping source '%s' from the rebuild, its agent is no longer active", source.id)
            return None

        if entry["job_id"] is not None:
            job = db.get(AgentJob, entry["job_id"])
            if job is None:
                return None
            if job.status not in TERMINAL_JOB_STATUSES:
                return entry
            if _job_is_full(job):
                return None
            # Our job was coalesced into a non-full scan that has now finished, so the
            # full reindex still has to be queued.
        return self._retry_remote(db, source, entry)

    def _retry_remote(self, db: Session, source: Source, entry: dict[str, Any]) -> dict[str, Any]:
        """Queue the full reindex for a waiting source that has no job yet."""
        try:
            job = self._dispatch(db, source.id)
            db.commit()
        except (RemoteAgentsDisabledError, AgentUnavailableError):
            db.rollback()
            entry["job_id"] = None
            return entry
        except Exception:
            db.rollback()
            logger.exception("Retrying the rebuild for remote source '%s' failed", source.id)
            entry["job_id"] = None
            return entry
        entry["job_id"] = job.id
        return entry

    def _cancel_pending_job(self, db: Session, job_id: str | None) -> None:
        if job_id is None:
            return
        job = db.get(AgentJob, job_id)
        if job is not None and job.status == "pending":
            AgentJobService(db).cancel(job_id)
            db.commit()


def _job_is_full(job: AgentJob) -> bool:
    try:
        return json.loads(job.payload).get("full") is True
    except (TypeError, ValueError):
        return False


def start_index_rebuild_if_enabled(engine, search_service) -> IndexRebuildService | None:
    if not settings.index_auto_rebuild:
        return None
    service = IndexRebuildService(engine, search_service)
    service.start_in_background()
    return service
