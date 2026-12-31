# Copyright (C) 2025 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""
Indexing service with incremental logic
Orchestrates file scanning, extraction, and Meilisearch indexing
"""

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import DBAPIError, PendingRollbackError
from sqlalchemy.orm import Session

from ..config import settings
from ..models import IndexedFile, Source
from ..schemas import Document
from .app_settings import AppSettingsService
from .extractor_config import choose_extractor
from .full_reindex_flags import clear_needs_full_reindex, needs_full_reindex
from .scanner import FileScanner
from .search import INDEX_TASK_WAIT_MS, IndexTaskFailedError, SearchService

logger = logging.getLogger(__name__)

# Batches submitted but not yet confirmed. Lets Meilisearch batch the adds instead of
# waiting on each one, and keeps memory bounded to this many batches.
INDEX_WINDOW = 20
DELETE_BATCH_SIZE = 100


@dataclass
class _PendingBatch:
    """A submitted batch waiting for its task. Holds ids and paths only, never the document bodies."""

    task_uid: Any
    doc_ids: list[str]
    paths: list[str]
    # size and mtime as they were when the file was read for this batch, parallel to paths.
    # Settling writes these back, so a file edited while the batch was pending gets reindexed.
    versions: list[tuple[int, datetime]]


def document_id_for_path(source_id: str, file_path: str) -> str:
    path_hash = hashlib.sha256(file_path.encode()).hexdigest()[:12]
    return f"{source_id}--{path_hash}"


class IndexingStats:
    """Statistics for an indexing run"""

    def __init__(self):
        self.total_scanned = 0
        self.new_files = 0
        self.modified_files = 0
        self.unchanged_files = 0
        self.deleted_files = 0
        self.successful = 0
        self.failed = 0
        self.skipped = 0  # Unsupported file types
        self.errors: list[dict[str, str]] = []
        # Files the engine rejected or never confirmed. A full run with any of these
        # still needs another full run, so the callers must keep their reindex error.
        self.engine_incomplete = 0
        self.needs_full_reindex = False

    def to_dict(self) -> dict:
        """Convert stats to dictionary"""
        return {
            "total_scanned": self.total_scanned,
            "new_files": self.new_files,
            "modified_files": self.modified_files,
            "unchanged_files": self.unchanged_files,
            "deleted_files": self.deleted_files,
            "successful": self.successful,
            "failed": self.failed,
            "skipped": self.skipped,
            "error_count": len(self.errors),
            "errors": self.errors[:100],  # Limit to first 100 errors
        }


class IndexingService:
    """
    Service for indexing files from a source

    Handles:
    - Incremental indexing (only changed files)
    - File scanning with glob patterns
    - Document extraction
    - Meilisearch indexing
    - Error tracking and recovery
    """

    def __init__(self, db: Session, search_service: SearchService):
        """
        Initialize indexing service

        Args:
            db: Database session
            search_service: Search service instance
        """
        self.db = db
        self.search_service = search_service
        # While a run is active, every indexed_files row it knows about, keyed by (source_id, path).
        # Filled from the table when the run starts and added to as the run goes. A lookup by path
        # against the table scans every row of the source once it's big (the planner uses the
        # source_id index), so a run can't do one per file. None means no run is active.
        self._run_rows: dict[tuple[str, str], IndexedFile] | None = None

    async def index_source(self, source_id: str, full: bool = False) -> IndexingStats:
        """Run index_source. The session keeps its loaded rows across the batch commits."""
        # Every commit would expire the rows loaded for this run, and each would then reload
        # on its next read. This session is the only writer for them during the run.
        previous = self.db.expire_on_commit
        self.db.expire_on_commit = False
        try:
            return await self._index_source(source_id, full)
        finally:
            self.db.expire_on_commit = previous
            self._run_rows = None

    async def _index_source(self, source_id: str, full: bool = False) -> IndexingStats:
        """
        Index or reindex a source

        Args:
            source_id: ID of source to index
            full: If True, clear all existing data and rebuild from scratch

        Returns:
            IndexingStats with results

        Raises:
            ValueError: If source not found
        """
        # Get source from database. populate_existing: this session may have cached it before a delete.
        source = self.db.get(Source, source_id, populate_existing=True)
        if not source:
            raise ValueError(f"Source not found: {source_id}")

        # Track timing for performance metrics
        start_time = time.time()

        logger.info(
            f"Starting indexing for source: '{source.name}' (ID: {source.id}) "
            f"at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )

        stats = IndexingStats()
        total_bytes_processed = 0  # Track bytes for throughput metrics

        root_path = Path(source.root_path)
        if not root_path.exists():
            raise FileNotFoundError(f"Root path does not exist: {source.root_path}")
        if not root_path.is_dir():
            raise ValueError(f"Root path is not a directory: {source.root_path}")

        # A failed rebuild left this source's documents unverified, and an incremental scan
        # would skip every unchanged file, so it has to run full.
        if needs_full_reindex(self.db, source_id):
            full = True
            logger.info(f"Source '{source.name}' needs a full reindex, running it in full")

        # Full reindex: clear existing documents to handle migration or fix corruption
        if full:
            # Keep the paths we know about. Marking the rows unconfirmed (and committing) means a
            # reset that fails or times out still leaves the next scan able to remove deleted files.
            # Rows are only dropped once the engine confirms the reset.
            from sqlalchemy import delete

            self.db.execute(
                update(IndexedFile)
                .where(IndexedFile.source_id == source_id)
                .values(status="unconfirmed", error_message="full reset not confirmed")
            )
            self.db.commit()
            # Not caught: if the reset fails, the run must fail too
            escaped_id = json.dumps(source_id)
            await self.search_service.delete_documents_by_filter_confirmed(
                f"source_id = {escaped_id}", timeout_ms=INDEX_TASK_WAIT_MS
            )
            self.db.execute(delete(IndexedFile).where(IndexedFile.source_id == source_id))
            self.db.commit()
            logger.info(f"Full reindex: cleared existing documents for source '{source_id}'")

        try:
            # Parse include/exclude patterns
            include_patterns = (
                json.loads(source.include_patterns) if source.include_patterns else None
            )
            exclude_patterns = (
                json.loads(source.exclude_patterns) if source.exclude_patterns else None
            )

            # Scan files
            scanner = FileScanner(
                root_path=source.root_path,
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns,
            )

            # Get list of current files
            current_files = set()
            for file_path in scanner.scan():
                current_files.add(file_path)
                stats.total_scanned += 1

            scan_elapsed = time.time() - start_time
            logger.info(
                f"Scanned {stats.total_scanned} files for source '{source.name}' "
                f"in {scan_elapsed:.2f}s"
            )

            # Get previously indexed files for this source
            indexed_files_map = self._get_indexed_files_map(source_id)
            self._run_rows = {(source_id, path): row for path, row in indexed_files_map.items()}

            # Process current files
            documents_to_index = []
            versions_to_index: list[tuple[int, datetime]] = []
            pending_batches: list[_PendingBatch] = []
            files_processed = 0

            for file_path in list(current_files):
                files_processed += 1
                try:
                    # Check if file needs indexing
                    needs_indexing, reason = self._check_needs_indexing(
                        file_path, indexed_files_map
                    )

                    if not needs_indexing:
                        stats.unchanged_files += 1
                        logger.debug(f"Skipping unchanged file: {file_path}")
                        continue

                    # Track if this is new or modified
                    if reason == "new":
                        stats.new_files += 1
                    elif reason == "modified":
                        stats.modified_files += 1

                    # Read the version before extracting: if the file changes mid-extraction,
                    # the stored version is the older one and the next scan picks it up again
                    st = Path(file_path).stat()
                    version = (st.st_size, datetime.fromtimestamp(st.st_mtime))

                    # Extract document
                    document = await self._extract_document(file_path, source.id, source.name)

                    if document is None:
                        # File type not supported
                        stats.skipped += 1
                        logger.debug(f"Skipped unsupported file type: {file_path}")
                        self._update_indexed_file(
                            source_id, file_path, status="skipped", error="Unsupported file type"
                        )
                        continue

                    # A value that can't be serialised would fail the whole batch later, so catch it here
                    document.model_dump(mode="json")

                    # Add to batch for indexing
                    documents_to_index.append(document)
                    versions_to_index.append(version)
                    total_bytes_processed += document.size_bytes

                    # Update indexed_files table
                    self._update_indexed_file(source_id, file_path, status="success", version=version)

                    stats.successful += 1

                    # Batch index using configurable batch size
                    if len(documents_to_index) >= settings.meilisearch_batch_size:
                        logger.debug(
                            f"Indexing batch of {len(documents_to_index)} documents to Meilisearch"
                        )
                        await self._submit_batch(
                            source_id, documents_to_index, versions_to_index, pending_batches, stats
                        )
                        documents_to_index = []
                        versions_to_index = []

                    # Progress reporting
                    if files_processed % settings.indexing_progress_interval == 0:
                        elapsed = time.time() - start_time
                        rate = files_processed / elapsed if elapsed > 0 else 0
                        logger.info(
                            f"Progress: {files_processed}/{stats.total_scanned} files processed "
                            f"({stats.successful} indexed, {stats.failed} failed, "
                            f"{stats.skipped} skipped) - {rate:.1f} files/sec"
                        )

                except FileNotFoundError:
                    logger.info(f"File deleted during indexing: {file_path}")
                    current_files.discard(file_path)
                    # _handle_deleted_files will clean up DB/Meilisearch at end of run

                except (DBAPIError, PendingRollbackError):
                    # The session is unusable after a database error, so the run's rollback
                    # has to see the original error. Catching it here would record a file failure.
                    raise

                except Exception as e:
                    logger.warning(
                        f"Failed to index file '{Path(file_path).name}': {type(e).__name__}: {e}",
                        extra={"file_path": file_path, "error": str(e)},
                    )
                    stats.failed += 1
                    stats.errors.append({"file": file_path, "error": str(e)})

                    # Update indexed_files with error
                    self._update_indexed_file(source_id, file_path, status="failed", error=str(e))
                    if file_path in indexed_files_map:
                        await self._remove_stale_document(source_id, file_path)

            # Index remaining documents
            if documents_to_index:
                logger.debug(f"Indexing final batch of {len(documents_to_index)} documents")
                await self._submit_batch(
                    source_id, documents_to_index, versions_to_index, pending_batches, stats
                )
            # Nothing counts as indexed until every submitted task has finished
            while pending_batches:
                await self._settle_oldest_batch(source_id, pending_batches, stats)

            # Handle deleted files (in DB but not in current scan)
            deleted_count = await self._handle_deleted_files(
                source_id, current_files, indexed_files_map
            )
            stats.deleted_files = deleted_count

            if full:
                # Only a clean full run clears the flag. Extraction failures don't count here:
                # a corrupt file fails every run, and keeping the flag would make every scan full.
                stats.needs_full_reindex = stats.engine_incomplete > 0
                if not stats.needs_full_reindex:
                    # Same transaction as the final commit, so a failed run keeps the flag
                    clear_needs_full_reindex(self.db, source_id, commit=False)
            # Commit all database changes
            self.db.commit()

            # Calculate final metrics
            elapsed_time = time.time() - start_time
            files_per_sec = stats.successful / elapsed_time if elapsed_time > 0 else 0
            mb_per_sec = (
                (total_bytes_processed / (1024 * 1024)) / elapsed_time if elapsed_time > 0 else 0
            )

            logger.info(
                f"✓ Indexing complete for '{source.name}': "
                f"{stats.successful} successful, {stats.failed} failed, "
                f"{stats.skipped} skipped, {stats.deleted_files} deleted "
                f"({stats.unchanged_files} unchanged) | "
                f"Scanned {stats.total_scanned} files in {elapsed_time:.2f}s | "
                f"Performance: {files_per_sec:.1f} files/sec, {mb_per_sec:.2f} MB/sec"
            )

            # Log errors summary if any failures
            if stats.failed > 0:
                logger.warning(
                    f"Indexing completed with {stats.failed} failures for '{source.name}'. "
                    f"First 5 errors: {stats.errors[:5]}"
                )

        except Exception as e:
            logger.error(f"Fatal error during indexing: {e}")
            self.db.rollback()
            raise

        return stats

    async def _submit_batch(
        self,
        source_id: str,
        documents: list[Document],
        versions: list[tuple[int, datetime]],
        pending: list[_PendingBatch],
        stats: IndexingStats,
    ) -> None:
        """Queue a batch in Meilisearch without waiting, and settle the oldest one once the window is full.

        The files were already marked success when they were extracted, so a batch the
        engine rejects is turned back into failures when it is settled.
        """
        batch = _PendingBatch(
            task_uid=None,
            doc_ids=[d.id for d in documents],
            paths=[d.path for d in documents],
            versions=versions,
        )
        # Commit before the engine sees the batch. If the process stops after Meilisearch
        # accepts it, the next scan still has these paths and can delete the ones that are gone.
        self._persist_batch_status(
            source_id, batch, "unconfirmed", "batch submitted, outcome not confirmed yet"
        )
        try:
            task = await self.search_service.index_documents(documents)
            batch.task_uid = task.get("task_uid") or task.get("taskUid")
            if batch.task_uid is None:
                raise RuntimeError("no task id returned from Meilisearch")
        except Exception as e:
            # No task to wait on, so the engine's answer is unknown. Same handling as a lost reply.
            self._unconfirm_batch(source_id, batch, stats, e)
            return
        pending.append(batch)
        while len(pending) > INDEX_WINDOW:
            await self._settle_oldest_batch(source_id, pending, stats)

    async def _settle_oldest_batch(
        self, source_id: str, pending: list[_PendingBatch], stats: IndexingStats
    ) -> None:
        batch = pending.pop(0)
        try:
            await self.search_service.wait_for_index_task(batch.task_uid, timeout_ms=INDEX_TASK_WAIT_MS)
        except IndexTaskFailedError as e:
            await self._fail_batch(source_id, batch, stats, e)
        except Exception as e:
            self._unconfirm_batch(source_id, batch, stats, e)
        else:
            self._persist_batch_status(source_id, batch, "success", None)

    def _persist_batch_status(
        self, source_id: str, batch: _PendingBatch, status: str, error: str | None
    ) -> None:
        """Write a batch's rows and commit now, so the writer lock is held only for this write."""
        for path, version in zip(batch.paths, batch.versions, strict=True):
            self._update_indexed_file(source_id, path, status=status, error=error, version=version)
        self.db.commit()

    async def _fail_batch(
        self, source_id: str, batch: _PendingBatch, stats: IndexingStats, error: Exception
    ) -> None:
        """Meilisearch says the batch was not applied: mark its files failed and drop older copies."""
        logger.warning(f"Meilisearch rejected a batch of {len(batch.paths)} documents: {error}")
        self._mark_batch(source_id, batch, stats, "failed", str(error))
        try:
            # the engine may still hold older copies of these documents, so drop them
            await self.search_service.delete_documents_confirmed(batch.doc_ids)
        except Exception as delete_error:
            logger.warning(f"Could not remove stale entries for a rejected batch: {delete_error}")

    def _unconfirm_batch(
        self, source_id: str, batch: _PendingBatch, stats: IndexingStats, error: Exception
    ) -> None:
        """The wait timed out or the connection dropped, so we don't know if the batch landed.

        Don't delete anything here: a delete queued now can run after an add that succeeds later,
        and that would remove files we indexed. The files are marked unconfirmed, and the next scan
        sends them again. Re-adding the same document ids is harmless.
        """
        logger.warning(f"Could not confirm a batch of {len(batch.paths)} documents: {error}")
        self._mark_batch(
            source_id, batch, stats, "unconfirmed", f"batch outcome not confirmed: {error}"
        )

    def _mark_batch(
        self, source_id: str, batch: _PendingBatch, stats: IndexingStats, status: str, error: str
    ) -> None:
        for path in batch.paths:
            stats.successful -= 1
            stats.failed += 1
            stats.errors.append({"file": path, "error": error})
        stats.engine_incomplete += len(batch.paths)
        self._persist_batch_status(source_id, batch, status, error)

    def _get_indexed_files_map(self, source_id: str) -> dict[str, IndexedFile]:
        """
        Get map of previously indexed files for a source

        Args:
            source_id: Source ID

        Returns:
            Dictionary mapping file path to IndexedFile record
        """
        stmt = select(IndexedFile).where(IndexedFile.source_id == source_id)
        indexed_files = self.db.execute(stmt).scalars().all()

        return {indexed_file.path: indexed_file for indexed_file in indexed_files}

    def _check_needs_indexing(
        self, file_path: str, indexed_files_map: dict[str, IndexedFile]
    ) -> tuple[bool, str | None]:
        """
        Check if a file needs to be indexed

        Args:
            file_path: Path to file
            indexed_files_map: Map of previously indexed files

        Returns:
            Tuple of (needs_indexing, reason)
            reason is one of: "new", "modified", "unconfirmed", "failed", None
        """
        # Get file stats
        path = Path(file_path)
        stat = path.stat()
        size = stat.st_size
        mtime = int(stat.st_mtime)

        # Check if file was previously indexed
        if file_path not in indexed_files_map:
            return True, "new"

        indexed_file = indexed_files_map[file_path]

        # Check if file has been modified (size or mtime changed)
        # Convert both datetimes to timestamps for reliable comparison
        try:
            indexed_mtime = (
                int(indexed_file.modified_at.timestamp()) if indexed_file.modified_at else 0
            )
        except (OSError, OverflowError):
            # Handle edge cases like dates before 1970 on Windows
            indexed_mtime = 0

        # Outcome unknown last time: send the file again whatever its size and mtime
        if indexed_file.status == "unconfirmed":
            return True, "unconfirmed"

        if indexed_file.size_bytes != size or indexed_mtime != mtime:
            return True, "modified"

        # A rejected batch records size and mtime even though its files are missing from search.
        if indexed_file.status == "failed":
            return True, "failed"

        # File is unchanged
        return False, None

    async def _extract_document(
        self, file_path: str, source_id: str, source_name: str
    ) -> Document | None:
        """
        Extract document content using appropriate extractor

        Args:
            file_path: Path to file
            source_id: Source ID
            source_name: Source name

        Returns:
            Extracted Document or None if no suitable extractor
        """
        app_settings = AppSettingsService(self.db).get_settings()
        extractor = choose_extractor(file_path, source_id, source_name, app_settings)
        if extractor is None:
            return None

        """Configured by choose_extractor; extraction remains asynchronous below."""
        """configurable_extractors = [
            "set_index_gps_metadata",
            "set_max_text_file_size_mb",
            "set_max_pdf_file_size_mb",
            "set_max_office_file_size_mb",
            "set_image_metadata_max_size_mb",
            "set_raw_metadata_mode",
            "set_epub_extraction_max_size_mb",
            "set_comic_extraction_max_size_mb",
            "set_media_metadata_mode",
            "set_media_probe_max_size_mb",
        ]
        if any(hasattr(extractor, name) for name in configurable_extractors):
            app_settings = AppSettingsService(self.db).get_settings()
        if hasattr(extractor, "set_index_gps_metadata"):
            extractor.set_index_gps_metadata(app_settings.index_gps_metadata)
        if hasattr(extractor, "set_max_text_file_size_mb"):
            extractor.set_max_text_file_size_mb(app_settings.max_text_file_size_mb)
        if hasattr(extractor, "set_max_pdf_file_size_mb"):
            extractor.set_max_pdf_file_size_mb(app_settings.max_pdf_file_size_mb)
        if hasattr(extractor, "set_max_office_file_size_mb"):
            extractor.set_max_office_file_size_mb(app_settings.max_office_file_size_mb)
        if hasattr(extractor, "set_image_metadata_max_size_mb"):
            extractor.set_image_metadata_max_size_mb(app_settings.image_metadata_max_size_mb)
        if hasattr(extractor, "set_raw_metadata_mode"):
            extractor.set_raw_metadata_mode(app_settings.raw_metadata_mode)
        if hasattr(extractor, "set_epub_extraction_max_size_mb"):
            extractor.set_epub_extraction_max_size_mb(app_settings.epub_extraction_max_size_mb)
        if hasattr(extractor, "set_comic_extraction_max_size_mb"):
            extractor.set_comic_extraction_max_size_mb(app_settings.comic_extraction_max_size_mb)
        if hasattr(extractor, "set_media_metadata_mode"):
            extractor.set_media_metadata_mode(app_settings.media_metadata_mode)
        if hasattr(extractor, "set_media_probe_max_size_mb"):
            extractor.set_media_probe_max_size_mb(app_settings.media_probe_max_size_mb)"""

        # Extract with timeout
        document = await extractor.extract_with_timeout(file_path)

        return document

    async def retry_failed_file(self, source: Source, file_path: str) -> str:
        """
        Retry indexing a single failed file.

        Returns one of: success, skipped, failed, unconfirmed. Same outcome rules as the batch
        path: an engine rejection marks the file failed and removes its old entry, while an
        unknown outcome (timeout, lost connection) only marks it unconfirmed and deletes nothing.
        """
        try:
            document = await self._extract_document(file_path, source.id, source.name)
        except Exception as e:
            logger.warning(
                f"Failed to clean failed file '{Path(file_path).name}': {type(e).__name__}: {e}",
                extra={"file_path": file_path, "error": str(e)},
            )
            self._update_indexed_file(source.id, file_path, status="failed", error=str(e))
            await self._remove_stale_document(source.id, file_path)
            return "failed"

        if document is None:
            self._update_indexed_file(
                source.id,
                file_path,
                status="skipped",
                error="Unsupported file type",
            )
            return "skipped"

        try:
            await self.search_service.index_documents_confirmed([document], timeout_ms=INDEX_TASK_WAIT_MS)
        except IndexTaskFailedError as e:
            logger.warning(f"Meilisearch rejected '{Path(file_path).name}': {e}")
            self._update_indexed_file(source.id, file_path, status="failed", error=str(e))
            await self._remove_stale_document(source.id, file_path)
            return "failed"
        except Exception as e:
            logger.warning(f"Could not confirm '{Path(file_path).name}': {type(e).__name__}: {e}")
            self._update_indexed_file(
                source.id, file_path, status="unconfirmed", error=f"batch outcome not confirmed: {e}"
            )
            return "unconfirmed"

        self._update_indexed_file(source.id, file_path, status="success")
        return "success"

    def _update_indexed_file(
        self,
        source_id: str,
        file_path: str,
        status: str = "success",
        error: str | None = None,
        version: tuple[int, datetime] | None = None,
    ):
        """
        Update or create indexed_files record

        Args:
            source_id: Source ID
            file_path: File path
            status: Status (success, failed, skipped)
            error: Error message if any
            version: (size, mtime) read when the file was extracted. Without it the file is stat'd now.
        """
        if version is not None:
            size_bytes, modified_at = version
        else:
            # Get file stats - handle case where file disappeared
            path = Path(file_path)
            try:
                stat = path.stat()
                size_bytes = stat.st_size
                modified_at = datetime.fromtimestamp(stat.st_mtime)
            except FileNotFoundError:
                # File was deleted between scan and now
                # Mark as failed so we can track it was attempted
                logger.warning(f"File disappeared before updating record: {file_path}")
                size_bytes = 0
                modified_at = datetime.now(timezone.utc).replace(tzinfo=None)
                status = "failed"
                error = error or "File not found during index update"
            except (OSError, PermissionError) as e:
                # Other file access errors
                logger.warning(f"Error accessing file during update: {file_path}: {e}")
                size_bytes = 0
                modified_at = datetime.now(timezone.utc).replace(tzinfo=None)
                status = "failed"
                error = error or f"File access error: {str(e)}"

        key = (source_id, file_path)
        if self._run_rows is not None:
            # a path the run hasn't seen has no row yet, so there's no need to ask the table
            indexed_file = self._run_rows.get(key)
        else:
            # outside a run (single retry from the API), so the table is the only place to look
            stmt = select(IndexedFile).where(
                IndexedFile.source_id == source_id, IndexedFile.path == file_path
            )
            indexed_file = self.db.execute(stmt).scalar_one_or_none()

        if indexed_file:
            # Update existing record
            indexed_file.size_bytes = size_bytes
            indexed_file.modified_at = modified_at
            indexed_file.indexed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            indexed_file.status = status
            indexed_file.error_message = error
        else:
            # Create new record
            indexed_file = IndexedFile(
                source_id=source_id,
                path=file_path,
                size_bytes=size_bytes,
                modified_at=modified_at,
                indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
                status=status,
                error_message=error,
            )
            self.db.add(indexed_file)
            if self._run_rows is not None:
                self._run_rows[key] = indexed_file

    async def _remove_stale_document(self, source_id: str, file_path: str) -> None:
        """Drop the old index entry for a file that can no longer be indexed"""
        try:
            await self.search_service.delete_document(document_id_for_path(source_id, file_path))
        except Exception as e:
            # Left for the next successful run or clear-stale to pick up
            logger.warning(f"Could not remove stale index entry for '{Path(file_path).name}': {e}")

    async def _handle_deleted_files(
        self, source_id: str, current_files: set, indexed_files_map: dict[str, IndexedFile]
    ) -> int:
        """
        Handle files that were indexed but no longer exist

        Removed files are deleted from Meilisearch in confirmed batches. A row is only dropped
        once its batch is confirmed. If the delete fails or its outcome is unknown, the row stays
        as unconfirmed, so the next scan sees the path as removed and tries again.

        Args:
            source_id: Source ID
            current_files: Set of currently scanned file paths
            indexed_files_map: Map of previously indexed files

        Returns:
            Number of deleted files confirmed in this run
        """
        removed = [
            (path, row) for path, row in indexed_files_map.items() if path not in current_files
        ]
        deleted_count = 0

        for start in range(0, len(removed), DELETE_BATCH_SIZE):
            batch = removed[start : start + DELETE_BATCH_SIZE]
            for path, _ in batch:
                logger.info(f"File deleted: {path}")
            doc_ids = [document_id_for_path(source_id, path) for path, _ in batch]
            try:
                await self.search_service.delete_documents_confirmed(doc_ids)
            except Exception as e:
                logger.warning(f"Could not confirm delete of {len(batch)} removed files: {e}")
                for _, row in batch:
                    row.status = "unconfirmed"
                    row.error_message = f"delete not confirmed: {e}"
                continue

            for _, row in batch:
                self.db.delete(row)
            deleted_count += len(batch)

        return deleted_count

    def get_source_status(self, source_id: str) -> dict[str, Any]:
        """
        Get indexing status for a source

        Args:
            source_id: Source ID

        Returns:
            Dictionary with status information
        """
        # Get source
        source = self.db.get(Source, source_id)
        if not source:
            raise ValueError(f"Source not found: {source_id}")

        # Get indexed files stats via SQL aggregation
        # imported here: scheduler imports this module at load time
        from .scheduler import source_lock_held

        # Batches in flight are unconfirmed until the run settles them, so a source that is
        # still indexing doesn't count them as failed.
        failed_statuses = ("failed",) if source_lock_held(source_id) else ("failed", "unconfirmed")

        stats_stmt = select(
            func.count().label("total"),
            func.sum(case((IndexedFile.status == "success", 1), else_=0)).label("successful"),
            func.sum(
                case((IndexedFile.status.in_(failed_statuses), 1), else_=0)
            ).label("failed"),
            func.sum(case((IndexedFile.status == "skipped", 1), else_=0)).label("skipped"),
            func.max(IndexedFile.indexed_at).label("last_indexed"),
        ).where(IndexedFile.source_id == source_id)
        row = self.db.execute(stats_stmt).one()

        total_files = row.total or 0
        successful = row.successful or 0
        failed = row.failed or 0
        skipped = row.skipped or 0
        last_indexed = row.last_indexed

        # Get failed files (only fetch the rows we actually need)
        failed_stmt = (
            select(IndexedFile.path, IndexedFile.error_message)
            .where(
                IndexedFile.source_id == source_id,
                IndexedFile.status.in_(failed_statuses),
            )
            .limit(50)
        )
        failed_files = [
            {"path": r.path, "error": r.error_message} for r in self.db.execute(failed_stmt).all()
        ]

        return {
            "source_id": source.id,
            "source_name": source.name,
            "total_files": total_files,
            "successful": successful,
            "failed": failed,
            "skipped": skipped,
            "last_indexed_at": last_indexed,
            "scan_schedule": source.scan_schedule,
            "last_scan_at": source.last_scan_at,
            "next_scan_at": source.next_scan_at,
            "failed_files": failed_files,
        }
