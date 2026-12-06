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

from meilisearch.errors import MeilisearchApiError
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from ..config import legacy_meili_mode, settings
from ..models import Agent, AgentJob, AppSetting, IndexedFile, Source
from .agent_auth import effective_agent_status
from .agent_jobs import AgentJobService
from .app_settings import AppSettingsService
from .full_reindex_flags import mark_needs_full_reindex
from .reindex_errors import clear_reindex_error, record_reindex_error
from .scan_dispatcher import AgentUnavailableError, RemoteAgentsDisabledError, ScanDispatcher
from .scheduler import get_source_lock, put_source_lock

logger = logging.getLogger(__name__)

STATE_KEY = "index_rebuild_state"
# Meilisearch's createdAt for the index the database was last populated against
GENERATION_KEY = "index_generation"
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
    state.setdefault("existing_jobs", [])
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


def _stored_generation(db: Session) -> str | None:
    row = db.get(AppSetting, GENERATION_KEY)
    return row.value if row is not None else None


def _save_generation(db: Session, generation: str | None) -> None:
    if generation is None:
        return
    row = db.get(AppSetting, GENERATION_KEY)
    if row is None:
        db.add(AppSetting(key=GENERATION_KEY, value=generation))
    else:
        row.value = generation
    db.commit()


def _is_busy(error: BaseException) -> bool:
    """A write lock another connection is holding. Transient, so the rebuild waits it out."""
    if not isinstance(error, OperationalError):
        return False
    message = str(error).lower()
    return "database is locked" in message or "database is busy" in message


def has_indexed_files(db: Session) -> bool:
    count = db.scalar(select(func.count()).select_from(IndexedFile).where(IndexedFile.status == "success"))
    return bool(count)


def index_is_empty(health: dict[str, Any]) -> bool:
    return health.get("document_count", 0) == 0 and not health.get("is_indexing", False)


def upgrade_failure_action() -> str:
    """What an admin does next. Recovery is manual, so this has to match the setup."""
    if legacy_meili_mode():
        first = "Restart the Meilisearch container, not OneSearch, so it tries the upgrade again. "
        fallback = "If it fails again, stop Meilisearch, delete its index volume and start it again. "
    else:
        first = "Restart OneSearch so Meilisearch tries the upgrade again. "
        fallback = "If it fails again, stop OneSearch, delete the search index volume and start it again. "
    if settings.index_auto_rebuild:
        tail = "OneSearch then rebuilds the index from your sources on its own."
    else:
        tail = "INDEX_AUTO_REBUILD is off, so run Full reindex on each source once it's back."
    return first + fallback + tail


def _field(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _upgrade_state(search_service) -> tuple[str, Any]:
    """
    The in-place upgrade as Meilisearch reports it: "running", "failed", "clear", or
    "unknown" when the task list can't be read. Unknown must not be taken as clear.
    """
    try:
        tasks = search_service.client.get_tasks({"types": ["upgradeDatabase"], "limit": 20})
    except MeilisearchApiError as error:
        # v1.12 has no upgradeDatabase task kind and rejects the filter, so it has no upgrade to wait on
        if error.code == "invalid_task_types":
            return "clear", None
        return "unknown", None
    except Exception:
        return "unknown", None
    results = tasks.get("results") if isinstance(tasks, dict) else getattr(tasks, "results", None)
    results = list(results or [])
    if any(_field(task, "status") in ("enqueued", "processing") for task in results):
        return "running", None
    newest_first = sorted(results, key=lambda task: _field(task, "uid") or 0, reverse=True)
    if newest_first and _field(newest_first[0], "status") == "failed":
        return "failed", newest_first[0]
    return "clear", None


def index_upgrade_failure(search_service) -> dict[str, Any] | None:
    """For the admin Status page: the in-place upgrade failed and the engine is stuck."""
    state, task = _upgrade_state(search_service)
    if state != "failed":
        return None
    error = _field(task, "error")
    message = error.get("message") if isinstance(error, dict) else None
    return {
        "task_uid": _field(task, "uid"),
        "message": message or "Meilisearch could not finish upgrading its index",
        "action": upgrade_failure_action(),
    }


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
    state = _load_state(db) if settings.index_auto_rebuild else None
    # with the rebuild off, a saved checkpoint stays put for when it's turned back on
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
    state = _load_state(db) if settings.index_auto_rebuild else None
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
    def __init__(self, engine, search_service, *, poll_seconds: float = 5.0, max_backoff_seconds: float = 60.0):
        self._session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        self._search = search_service
        self._poll_seconds = poll_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._thread: threading.Thread | None = None

    def start_in_background(self) -> None:
        self._thread = threading.Thread(target=self._guarded_run, name="index-rebuild", daemon=True)
        self._thread.start()

    def _guarded_run(self) -> None:
        attempt = 0
        while True:
            try:
                self.run_if_needed()
                return
            except OperationalError as error:
                if not _is_busy(error):
                    logger.exception("Index rebuild check failed")
                    return
                logger.warning("The database is busy, checking the index rebuild again")
                self._backoff(attempt)
                attempt += 1
            except Exception:
                logger.exception("Index rebuild check failed")
                return

    def run_if_needed(self) -> bool:
        """Resume an unfinished rebuild, or start one if the index is empty. True if it ran."""
        db = self._session_factory()
        try:
            # Nothing may be judged or dispatched until Meilisearch is up and not upgrading,
            # otherwise a resumed rebuild would mark every source done against a dead engine.
            health = self._wait_for_index(db)
            if health is None:
                return False
            # None when Meilisearch won't say, and then the generation can't be compared
            generation = self._search.index_generation()

            state = _load_state(db)
            if state is not None and generation is not None and state.get("generation") != generation:
                # the checkpoint's sources were done against an index that has since been replaced
                logger.warning("The saved rebuild was for a different search index. Starting it over.")
                state = None
                replaced = True
            else:
                replaced = False

            if state is None:
                source_ids = list(db.scalars(select(Source.id).order_by(Source.created_at)))
                stored = _stored_generation(db)
                index_changed = generation is not None and stored is not None and stored != generation
                needed = bool(source_ids) and (
                    replaced
                    or index_is_empty(health)
                    or (index_changed and has_indexed_files(db))
                )
                if not needed:
                    # the index is populated and nothing is missing, so this is the one to keep
                    _save_generation(db, generation)
                    return False
                state = {
                    "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "total": len(source_ids),
                    "pending": source_ids,
                    "waiting": [],
                    # jobs already queued now predate the rebuild and may be missing batches
                    "existing_jobs": list(db.scalars(
                        select(AgentJob.id).where(AgentJob.kind == "scan", AgentJob.active_key.is_not(None))
                    )),
                    "generation": generation,
                }
                _save_state(db, state)
                logger.warning(
                    "The search index is missing or was replaced, but %d source(s) were indexed before. "
                    "Rebuilding it.",
                    len(source_ids),
                )
            else:
                logger.info("Resuming search index rebuild, %d source(s) left", len(state["pending"]))

            self._run_steps(db, state)
            _save_generation(db, generation)
            _save_state(db, None)
            logger.info("Search index rebuild finished")
            return True
        finally:
            db.close()

    def _run_steps(self, db: Session, state: dict[str, Any]) -> None:
        """
        Works through the checkpoint until nothing is pending or waiting. When SQLite is busy
        the step is rolled back, the saved checkpoint is read again and the step runs over.
        """
        busy_retries = 0
        reload = False
        # A waiting source counts as done only once its full reindex finishes, so the
        # loop keeps going until nothing is pending and nothing is waiting.
        while state["pending"] or state["waiting"]:
            try:
                if reload:
                    saved = _load_state(db)
                    if saved is not None:
                        state = saved
                    reload = False
                self._step(db, state)
                busy_retries = 0
            except OperationalError as error:
                if not _is_busy(error):
                    raise
                db.rollback()
                reload = True
                logger.warning("The database is busy, retrying the rebuild step from the saved checkpoint")
                self._backoff(busy_retries)
                busy_retries += 1

    def _step(self, db: Session, state: dict[str, Any]) -> None:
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

    def _wait_for_index(self, db: Session) -> dict[str, Any] | None:
        """
        Health once Meilisearch is reachable and its index can be judged, or None when
        there's nothing to judge. Keeps retrying while a saved rebuild or an indexed
        library could still need one. A failed upgrade is held, not rebuilt against.
        """
        attempt = 0
        reported_failure = None
        while True:
            if _load_state(db) is None and not has_indexed_files(db):
                return None
            saved = _load_state(db) is not None
            health = self._search.health_check()
            # Health can be "available" before the index is set up, and then the counts are
            # zeros. Only connect() sets the index, so wait for it before trusting the counts.
            if health.get("status") != "available" or self._search.index is None:
                # the backend can come up before Meilisearch does
                self._search.connect()
            else:
                state, failed = _upgrade_state(self._search)
                if state == "failed":
                    uid = _field(failed, "uid")
                    if uid != reported_failure:
                        reported_failure = uid
                        logger.error(
                            "Meilisearch's in-place upgrade failed (task %s). The index is not "
                            "rebuilt until it is fixed. %s", uid, upgrade_failure_action(),
                        )
                elif state == "clear":
                    # zero documents while indexing isn't a reading yet, so look again
                    if saved or health.get("document_count", 0) > 0 or not health.get("is_indexing", False):
                        return health
            self._backoff(attempt)
            attempt += 1

    def _backoff(self, attempt: int) -> None:
        delay = min(self._poll_seconds * (2 ** min(attempt, 10)), self._max_backoff_seconds)
        time.sleep(delay)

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
            stats = self._dispatch(db, source_id)
            source.last_scan_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            # a full run with rejected files is not a finished rebuild, so the error stays
            if not getattr(stats, "needs_full_reindex", False):
                clear_reindex_error(db, source_id)
            logger.info("Rebuilt search index for source '%s'", source_id)
        except Exception as error:
            db.rollback()
            if _is_busy(error):
                raise
            logger.exception("Rebuilding source '%s' failed, moving on", source_id)
            record_reindex_error(db, source_id, error)
            # the old documents may be unverified now, so the next local scan has to be full
            mark_needs_full_reindex(db, source_id)
        finally:
            lock.release()
            put_source_lock(source_id)
        return None

    def _queue_remote(self, db: Session, source_id: str, agent_id: str | None) -> dict[str, Any] | None:
        try:
            job = self._dispatch(db, source_id)
            db.commit()
        except (RemoteAgentsDisabledError, AgentUnavailableError) as error:
            db.rollback()
            logger.warning("Remote source '%s' waits for its agent (%s)", source_id, type(error).__name__)
            return {"source_id": source_id, "agent_id": agent_id, "job_id": None}
        except Exception as error:
            db.rollback()
            if _is_busy(error):
                raise
            logger.exception("Queueing a rebuild for remote source '%s' failed, moving on", source_id)
            record_reindex_error(db, source_id, error)
            return None
        return {"source_id": source_id, "agent_id": agent_id, "job_id": job.id}

    def _check_waiting(self, db: Session, state: dict[str, Any]) -> None:
        """Drop waiting sources that are finished or can't finish, retry the ones without a job."""
        db.expire_all()
        kept = []
        for entry in state["waiting"]:
            updated = self._advance_waiting(db, state, entry)
            if updated is not None:
                kept.append(updated)
        state["waiting"] = kept

    def _advance_waiting(self, db: Session, state: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any] | None:
        """The entry as it should be kept, or None when it leaves the waiting list."""
        source = db.get(Source, entry["source_id"])
        if source is None or source.location_type != "agent" or source.agent_id != entry["agent_id"]:
            # deleted, or moved off the agent it was queued for
            self._cancel_pending_job(db, entry["job_id"])
            return None
        agent = db.get(Agent, source.agent_id)
        job = db.get(AgentJob, entry["job_id"]) if entry["job_id"] is not None else None
        if agent is None or agent.status == "revoked":
            # terminal: the source stays unrebuilt, so the admin needs to see why
            self._cancel_pending_job(db, entry["job_id"])
            record_reindex_error(db, source.id, RuntimeError("The agent was revoked before its full reindex finished"))
            logger.warning("Dropping source '%s' from the rebuild, its agent was revoked", source.id)
            return None
        if agent.status == "disabled" and (job is None or job.status not in TERMINAL_JOB_STATUSES):
            # disabling is reversible, so the source keeps waiting. A job still queued for the agent
            # would just sit there; cancel it and queue again when the agent is approved.
            if job is not None and job.status == "pending":
                self._cancel_pending_job(db, job.id)
                entry["job_id"] = None
            return entry

        if entry["job_id"] is not None:
            if job is None:
                return None
            if job.status not in TERMINAL_JOB_STATUSES:
                return entry
            if _job_is_full(job) and job.id not in state["existing_jobs"]:
                # the full reindex the rebuild asked for is over. A completed scan has already
                # cleared the error, or recorded the files that failed inside it.
                if job.status != "completed":
                    record_reindex_error(db, source.id, RuntimeError(_job_failure_message(job)))
                return None
            # Either coalesced into a non-full scan that has now finished, or a job that was
            # already queued before the index was lost. Neither restores the batches we need.
        return self._retry_remote(db, source.id, entry)

    def _retry_remote(self, db: Session, source_id: str, entry: dict[str, Any]) -> dict[str, Any] | None:
        """Queue the full reindex for a waiting source that has no job yet."""
        try:
            job = self._dispatch(db, source_id)
            db.commit()
        except (RemoteAgentsDisabledError, AgentUnavailableError):
            db.rollback()
            entry["job_id"] = None
            return entry
        except Exception as error:
            db.rollback()
            if _is_busy(error):
                raise
            logger.exception("Retrying the rebuild for remote source '%s' failed", source_id)
            record_reindex_error(db, source_id, error)
            return None
        entry["job_id"] = job.id
        return entry

    def _cancel_pending_job(self, db: Session, job_id: str | None) -> None:
        if job_id is None:
            return
        job = db.get(AgentJob, job_id)
        if job is not None and job.status == "pending":
            AgentJobService(db).cancel(job_id)
            db.commit()


def _job_failure_message(job: AgentJob) -> str:
    if job.error:
        return job.error
    return "The agent's full reindex was cancelled" if job.status == "cancelled" else "The agent's full reindex failed"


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
