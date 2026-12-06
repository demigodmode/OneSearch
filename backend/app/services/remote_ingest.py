"""Validation and durable ingestion boundary for on-agent document batches."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from onesearch_shared import (
    REMOTE_MAX_BATCH_BYTES,
    REMOTE_MAX_MANIFEST_PAGE_BYTES,
    BatchAck,
    DocumentBatch,
    ScanCheckpoint,
    ScanManifestPage,
    ScanManifestPageAck,
    ScanPageOutcome,
    ScanPageOutcomeAck,
    ScanPathOutcomeStatus,
    canonical_wire_bytes,
    remote_path_hash,
)
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..models import (
    Agent,
    AgentBatch,
    AgentJob,
    AgentScanEntry,
    AgentScanPage,
    IndexedFile,
    Source,
)
from ..schemas import Document
from .agent_jobs import AgentJobService, JobConflict
from .preview_assets import app_data_preview_directory, delete_preview
from .reindex_errors import clear_reindex_error, record_reindex_error


def canonical_remote_path(path: str) -> str:
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        raise JobConflict("invalid remote document path")
    return path


def remote_document_id(source_id: str, path: str) -> str:
    return f"{source_id}--{remote_path_hash(path)[:12]}"


def _is_full_scan(job: AgentJob) -> bool:
    return bool(json.loads(job.payload).get("full"))


class RemoteIngestService:
    def __init__(self, db, search_service):
        self.db, self.search_service = db, search_service

    def _paged_scan_job(self, agent_id: str, job_id: str, lease_token: str) -> AgentJob:
        job = AgentJobService(self.db).lock_active_lease(agent_id, job_id, lease_token)
        agent = self.db.get(Agent, agent_id)
        try:
            payload = json.loads(job.payload)
        except (TypeError, json.JSONDecodeError) as error:
            raise JobConflict("invalid paged scan job") from error
        protocol_version = payload.get("protocol_version") if isinstance(payload, dict) else None
        if (
            job.kind != "scan"
            or job.source_id is None
            or job.processing_mode not in {"on_agent", "on_server"}
            or agent is None
            or agent.protocol_version != 3
            or type(protocol_version) is not int
            or protocol_version != 3
        ):
            raise JobConflict("invalid paged scan job")
        return job

    def _page_ack(self, page: AgentScanPage, *, duplicate: bool) -> ScanManifestPageAck:
        changed_paths = list(
            self.db.scalars(
                select(AgentScanEntry.path)
                .where(
                    AgentScanEntry.job_id == page.job_id,
                    AgentScanEntry.page_sequence == page.sequence,
                    AgentScanEntry.needs_processing.is_(True),
                )
                .order_by(AgentScanEntry.path)
            )
        )
        return ScanManifestPageAck(
            job_id=page.job_id,
            sequence=page.sequence,
            checksum=page.checksum,
            accepted_count=page.entry_count,
            changed_paths=changed_paths,
            duplicate=duplicate,
            checkpoint=ScanCheckpoint(cursor=page.cursor, scanned_count=page.scanned_count),
        )

    def _indexed_by_path(self, source_id: str, paths: list[str]) -> dict[str, IndexedFile]:
        indexed = {}
        for start in range(0, len(paths), 400):
            chunk = paths[start : start + 400]
            for item in self.db.scalars(
                select(IndexedFile).where(
                    IndexedFile.source_id == source_id, IndexedFile.path.in_(chunk)
                )
            ):
                indexed.setdefault(item.path, item)
        return indexed

    def _mark_failed(self, job_id: str, source_id: str, failures: dict[str, str]) -> None:
        # the old success row would make the next incremental scan skip the file
        if not failures:
            return
        indexed = self._indexed_by_path(source_id, list(failures))
        paths = list(failures)
        staged = {}
        for start in range(0, len(paths), 400):
            for entry in self.db.scalars(
                select(AgentScanEntry).where(
                    AgentScanEntry.job_id == job_id,
                    AgentScanEntry.path.in_(paths[start : start + 400]),
                )
            ):
                staged[entry.path] = entry
        for path, error in failures.items():
            row = indexed.get(path)
            if row is not None:
                row.status, row.error_message = "failed", error
                continue
            # A file with no row yet still needs one, or it counts as failed but never lists.
            entry = staged.get(path)
            size_bytes = entry.size_bytes if entry is not None else None
            modified_ns = entry.modified_at_ns if entry is not None else None
            self.db.add(
                IndexedFile(
                    source_id=source_id,
                    path=path,
                    size_bytes=size_bytes,
                    modified_at=(
                        None
                        if modified_ns is None
                        else datetime.fromtimestamp(
                            modified_ns // 1_000_000_000, timezone.utc
                        ).replace(tzinfo=None)
                    ),
                    modified_at_ns=modified_ns,
                    indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    status="failed",
                    error_message=error,
                )
            )

    def _settle_full_error(self, job: AgentJob) -> None:
        failed = self.db.scalar(
            select(func.count(AgentScanEntry.id)).where(
                AgentScanEntry.job_id == job.id, AgentScanEntry.outcome_status == "failed"
            )
        )
        if failed:
            noun = "file" if failed == 1 else "files"
            record_reindex_error(
                self.db,
                job.source_id,
                RuntimeError(f"{failed} {noun} failed during the full reindex"),
                commit=False,
            )
        else:
            clear_reindex_error(self.db, job.source_id, commit=False)

    def _first_staged_path(self, job_id: str, paths: list[str]) -> str | None:
        for start in range(0, len(paths), 400):
            repeated = self.db.scalar(
                select(AgentScanEntry.path)
                .where(
                    AgentScanEntry.job_id == job_id,
                    AgentScanEntry.path.in_(paths[start : start + 400]),
                )
                .limit(1)
            )
            if repeated is not None:
                return repeated
        return None

    @staticmethod
    def _modified_at_ns(item: IndexedFile) -> int | None:
        if item.modified_at_ns is not None:
            return item.modified_at_ns
        if item.modified_at is None:
            return None
        value = (
            item.modified_at.replace(tzinfo=timezone.utc)
            if item.modified_at.tzinfo is None
            else item.modified_at
        )
        return int(value.timestamp() * 1_000_000_000)

    def accept_manifest_page(
        self,
        agent_id: str,
        job_id: str,
        lease_token: str,
        submission: ScanManifestPage,
    ) -> ScanManifestPageAck:
        if len(canonical_wire_bytes(submission)) > REMOTE_MAX_MANIFEST_PAGE_BYTES:
            raise JobConflict("manifest page exceeds wire size limit")
        job = self._paged_scan_job(agent_id, job_id, lease_token)
        request = submission.page
        if request.job_id != job_id or request.source_id != job.source_id:
            raise JobConflict("invalid manifest page")

        existing = self.db.scalar(
            select(AgentScanPage).where(
                AgentScanPage.job_id == job_id, AgentScanPage.sequence == request.sequence
            )
        )
        if existing is not None:
            if existing.checksum != submission.checksum:
                raise JobConflict("manifest page checksum conflict")
            return self._page_ack(existing, duplicate=True)

        previous = self.db.scalar(
            select(AgentScanPage)
            .where(AgentScanPage.job_id == job_id)
            .order_by(AgentScanPage.sequence.desc())
            .limit(1)
        )
        if previous is None:
            if request.sequence != 0 or request.checkpoint.scanned_count < len(request.files):
                raise JobConflict("manifest page sequence conflict")
        else:
            minimum_count = previous.scanned_count + len(request.files)
            if (
                previous.is_final
                or request.sequence != previous.sequence + 1
                or request.checkpoint.scanned_count < minimum_count
                or request.checkpoint.cursor == previous.cursor
            ):
                raise JobConflict("manifest page sequence conflict")

        canonical_files = []
        paths = []
        for item in request.files:
            path = canonical_remote_path(item.path)
            if item.path_hash != remote_path_hash(path):
                raise JobConflict("manifest path hash mismatch")
            canonical_files.append((path, item))
            paths.append(path)
        if paths:
            repeated = self._first_staged_path(job_id, paths)
            if repeated is not None:
                raise JobConflict("manifest path already staged")

        indexed = self._indexed_by_path(job.source_id, paths)
        full = bool(json.loads(job.payload).get("full"))
        page = AgentScanPage(
            job_id=job_id,
            sequence=request.sequence,
            checksum=submission.checksum,
            cursor=request.checkpoint.cursor,
            scanned_count=request.checkpoint.scanned_count,
            is_final=request.final,
            entry_count=len(canonical_files),
        )
        entries = []
        for path, item in canonical_files:
            known = indexed.get(path)
            needs_processing = full or (
                known is None
                or known.status != "success"
                or known.size_bytes != item.size_bytes
                or self._modified_at_ns(known) != item.modified_at
                or (
                    bool(known.hash) and bool(item.content_hash) and known.hash != item.content_hash
                )
            )
            entries.append(
                AgentScanEntry(
                    job_id=job_id,
                    page_sequence=request.sequence,
                    path=path,
                    path_hash=item.path_hash,
                    size_bytes=item.size_bytes,
                    modified_at_ns=item.modified_at,
                    content_hash=item.content_hash,
                    needs_processing=needs_processing,
                )
            )
        try:
            with self.db.begin_nested():
                self.db.add(page)
                self.db.add_all(entries)
                self.db.flush()
        except IntegrityError as error:
            winner = self.db.scalar(
                select(AgentScanPage).where(
                    AgentScanPage.job_id == job_id,
                    AgentScanPage.sequence == request.sequence,
                )
            )
            if winner is None or winner.checksum != submission.checksum:
                raise JobConflict("manifest page conflict") from error
            return self._page_ack(winner, duplicate=True)
        return self._page_ack(page, duplicate=False)

    def accept_page_outcome(
        self,
        agent_id: str,
        job_id: str,
        lease_token: str,
        submission: ScanPageOutcome,
    ) -> ScanPageOutcomeAck:
        if len(canonical_wire_bytes(submission)) > REMOTE_MAX_MANIFEST_PAGE_BYTES:
            raise JobConflict("scan page outcome exceeds wire size limit")
        job = self._paged_scan_job(agent_id, job_id, lease_token)
        request = submission.outcome
        if (
            job.processing_mode != "on_agent"
            or request.job_id != job_id
            or request.source_id != job.source_id
        ):
            raise JobConflict("invalid scan page outcome")
        page = self.db.scalar(
            select(AgentScanPage).where(
                AgentScanPage.job_id == job_id, AgentScanPage.sequence == request.sequence
            )
        )
        if page is None or request.page_checksum != page.checksum:
            raise JobConflict("invalid scan page outcome")
        if page.outcome_checksum is not None:
            if page.outcome_checksum != submission.checksum:
                raise JobConflict("scan page outcome checksum conflict")
            return self._outcome_ack(page, duplicate=True)
        unsettled_previous = self.db.scalar(
            select(AgentScanPage.id)
            .where(
                AgentScanPage.job_id == job_id,
                AgentScanPage.sequence < request.sequence,
                AgentScanPage.settled_at.is_(None),
            )
            .limit(1)
        )
        if unsettled_previous is not None:
            raise JobConflict("scan page outcome is out of order")

        entries = list(
            self.db.scalars(
                select(AgentScanEntry).where(
                    AgentScanEntry.job_id == job_id,
                    AgentScanEntry.page_sequence == request.sequence,
                )
            )
        )
        changed = {item.path: item for item in entries if item.needs_processing}
        results = {item.path: item for item in request.results}
        if set(results) != set(changed):
            raise JobConflict("scan page outcome paths do not match changed paths")

        indexed = self._indexed_by_path(
            job.source_id,
            [
                path
                for path, result in results.items()
                if result.status is ScanPathOutcomeStatus.INDEXED
            ],
        )
        for path, result in results.items():
            if result.status is ScanPathOutcomeStatus.INDEXED:
                entry = changed[path]
                current = indexed.get(path)
                if (
                    current is None
                    or current.status != "success"
                    or current.size_bytes != entry.size_bytes
                    or self._modified_at_ns(current) != entry.modified_at_ns
                ):
                    raise JobConflict("indexed scan page outcome is not durable")
        for path, result in results.items():
            entry = changed[path]
            entry.outcome_status = result.status.value
            entry.failure_error = result.error
        self._mark_failed(
            job_id,
            job.source_id,
            {
                path: result.error or "extraction failed"
                for path, result in results.items()
                if result.status is ScanPathOutcomeStatus.FAILED
            },
        )
        page.outcome_checksum = submission.checksum
        page.settled_at = datetime.now(timezone.utc).replace(tzinfo=None)
        job.checkpoint = json.dumps(
            {
                "version": 2,
                "scan_page": {
                    "sequence": page.sequence,
                    "cursor": page.cursor,
                    "scanned_count": page.scanned_count,
                    "final": page.is_final,
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        self.db.flush()
        return self._outcome_ack(page, duplicate=False)

    def _outcome_ack(self, page: AgentScanPage, *, duplicate: bool) -> ScanPageOutcomeAck:
        settled_count = self.db.scalar(
            select(func.count(AgentScanEntry.id)).where(
                AgentScanEntry.job_id == page.job_id,
                AgentScanEntry.page_sequence == page.sequence,
                AgentScanEntry.outcome_status.is_not(None),
            )
        )
        return ScanPageOutcomeAck(
            job_id=page.job_id,
            sequence=page.sequence,
            checksum=page.outcome_checksum,
            settled_count=settled_count or 0,
            duplicate=duplicate,
            checkpoint=ScanCheckpoint(cursor=page.cursor, scanned_count=page.scanned_count),
        )

    async def accept_batch(
        self, agent_id: str, job_id: str, lease_token: str, batch: DocumentBatch
    ):
        if len(canonical_wire_bytes(batch)) > REMOTE_MAX_BATCH_BYTES:
            raise JobConflict("batch exceeds wire size limit")
        if batch.job_id != job_id:
            raise JobConflict("batch job mismatch")
        job = self._paged_scan_job(agent_id, job_id, lease_token)
        if job.processing_mode != "on_agent":
            raise JobConflict("invalid remote job")
        canonical = json.dumps(
            batch.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        checksum = hashlib.sha256(canonical.encode()).hexdigest()
        existing = self.db.scalar(
            select(AgentBatch).where(
                AgentBatch.job_id == job_id, AgentBatch.idempotency_key == batch.batch_id
            )
        )
        if existing is not None:
            if existing.checksum != checksum:
                raise JobConflict("batch checksum conflict")
            return BatchAck(
                batch_id=batch.batch_id, accepted_count=len(batch.documents), duplicate=True
            )
        try:
            with self.db.begin_nested():
                self.db.add(
                    AgentBatch(job_id=job_id, idempotency_key=batch.batch_id, checksum=checksum)
                )
                self.db.flush()
        except IntegrityError as error:
            winner = self.db.scalar(
                select(AgentBatch).where(
                    AgentBatch.job_id == job_id, AgentBatch.idempotency_key == batch.batch_id
                )
            )
            if winner is None or winner.checksum != checksum:
                raise JobConflict("batch checksum conflict") from error
            return BatchAck(
                batch_id=batch.batch_id, accepted_count=len(batch.documents), duplicate=True
            )
        await self.ingest(agent_id, job_id, batch)
        return BatchAck(
            batch_id=batch.batch_id, accepted_count=len(batch.documents), duplicate=False
        )

    async def ingest(self, agent_id: str, job_id: str, batch: DocumentBatch):
        job = self.db.get(AgentJob, job_id)
        if (
            job is None
            or job.agent_id != agent_id
            or job.source_id is None
            or not (
                job.processing_mode == "on_agent"
                or (job.processing_mode == "on_server" and job.kind == "extract_file")
            )
        ):
            raise JobConflict("invalid remote job")
        source = self.db.get(Source, job.source_id)
        if source is None:
            raise JobConflict("source missing")
        documents, wire_modified_at_ns = [], {}
        for item in batch.documents:
            path = canonical_remote_path(item.path)
            if item.source_id != source.id:
                raise JobConflict("document source mismatch")
            wire_modified_at_ns[path] = item.modified_at
            documents.append(
                Document(
                    id=remote_document_id(source.id, path),
                    source_id=source.id,
                    source_name=source.name,
                    path=path,
                    basename=path.rsplit("/", 1)[-1],
                    extension=path.rsplit(".", 1)[-1].lower() if "." in path else "",
                    type=item.metadata.get("type", "remote"),
                    size_bytes=item.size_bytes or 0,
                    modified_at=item.modified_at // 1_000_000_000,
                    indexed_at=int(datetime.now(timezone.utc).timestamp()),
                    content=item.content,
                    title=item.title,
                    metadata=dict(item.metadata),
                )
            )
        # Search is intentionally first: a failed external write never creates a receipt.
        if documents:
            confirmed = getattr(self.search_service, "index_documents_confirmed", None)
            await (
                confirmed(documents)
                if confirmed
                else self.search_service.index_documents(documents)
            )
        for doc in documents:
            record = self.db.scalar(
                select(IndexedFile).where(
                    IndexedFile.source_id == source.id, IndexedFile.path == doc.path
                )
            )
            if record is None:
                record = IndexedFile(source_id=source.id, path=doc.path)
                self.db.add(record)
            seconds = doc.modified_at
            record.size_bytes, record.modified_at = (
                doc.size_bytes,
                datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None),
            )
            record.modified_at_ns = wire_modified_at_ns[doc.path]
            record.hash, record.status, record.error_message = (
                remote_document_id(source.id, doc.path),
                "success",
                None,
            )
        return documents

    async def accept_server_document(self, agent_id: str, job_id: str, lease_token: str, document):
        """Idempotently ingest the normalized result of one temporary remote original."""
        jobs = AgentJobService(self.db)
        job = jobs.lock_active_lease(agent_id, job_id, lease_token)
        if job.kind != "extract_file" or job.processing_mode != "on_server":
            raise JobConflict("invalid remote extraction")
        payload = json.loads(job.payload)
        parent = self.db.get(AgentJob, payload.get("parent_job_id"))
        if (
            parent is None
            or parent.kind != "scan"
            or parent.processing_mode != "on_server"
            or parent.agent_id != agent_id
            or parent.source_id != job.source_id
            or document.source_id != job.source_id
            or document.path != payload.get("path")
        ):
            raise JobConflict("invalid remote extraction parent")
        receipt = hashlib.sha256(
            canonical_wire_bytes(
                DocumentBatch(job_id=job_id, batch_id="pending", documents=[document])
            )
        ).hexdigest()
        existing = self.db.scalar(
            select(AgentBatch).where(
                AgentBatch.job_id == job_id, AgentBatch.idempotency_key == "remote-result"
            )
        )
        if existing is None:
            self.db.add(
                AgentBatch(job_id=job_id, idempotency_key="remote-result", checksum=receipt)
            )
            self.db.flush()
            await self.ingest(
                agent_id,
                job_id,
                DocumentBatch(job_id=job_id, batch_id="remote-result", documents=[document]),
            )
        elif existing.checksum != receipt:
            raise JobConflict("remote extraction receipt conflict")
        jobs.complete(agent_id, job_id, lease_token, "succeeded")

    async def settle_server_parent(self, parent_id: str) -> str:
        """Settle a lease-released on-server scan only after all child work is terminal."""
        parent = self.db.get(AgentJob, parent_id)
        if (
            parent is None
            or parent.kind != "scan"
            or parent.processing_mode != "on_server"
            or parent.status != "running"
            or parent.lease_token_hash is not None
        ):
            raise JobConflict("invalid server parent")
        children = [
            child
            for child in self.db.scalars(select(AgentJob).where(AgentJob.kind == "extract_file"))
            if json.loads(child.payload).get("parent_job_id") == parent_id
        ]
        if any(
            child.status in {"pending", "claimed", "running", "cancelling"} for child in children
        ):
            return "running"
        if any(child.status in {"failed", "cancelled"} for child in children):
            self._mark_failed(
                parent.id,
                parent.source_id,
                {
                    json.loads(child.payload)["path"]: child.error or "remote extraction failed"
                    for child in children
                    if child.status == "failed"
                },
            )
            parent.status, parent.error, parent.active_key, parent.completed_at = (
                "failed",
                "remote child extraction failed",
                None,
                datetime.now(timezone.utc).replace(tzinfo=None),
            )
            return "failed"
        final_page = self.db.scalar(
            select(AgentScanPage).where(
                AgentScanPage.job_id == parent.id,
                AgentScanPage.is_final.is_(True),
            )
        )
        if final_page is not None:
            current = set(
                self.db.scalars(
                    select(AgentScanEntry.path).where(AgentScanEntry.job_id == parent.id)
                )
            )
        else:
            raise JobConflict("complete manifest required")
        rows = list(
            self.db.scalars(select(IndexedFile).where(IndexedFile.source_id == parent.source_id))
        )
        missing = [row for row in rows if row.path not in current]
        ids = [remote_document_id(parent.source_id, row.path) for row in missing]
        locked = self.db.execute(
            update(AgentJob)
            .where(
                AgentJob.id == parent.id,
                AgentJob.status == "running",
                AgentJob.lease_token_hash.is_(None),
            )
            .values(
                status="completed",
                active_key=None,
                completed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        if locked.rowcount != 1:
            return self.db.get(AgentJob, parent.id).status
        confirmed_many = getattr(self.search_service, "delete_documents_confirmed", None)
        try:
            if ids and confirmed_many:
                await confirmed_many(ids)
            elif ids:
                for document_id in ids:
                    confirmed = getattr(self.search_service, "delete_document_confirmed", None)
                    await (
                        confirmed(document_id)
                        if confirmed
                        else self.search_service.delete_document(document_id)
                    )
        except BaseException:
            self.db.rollback()
            raise
        for row in missing:
            delete_preview(
                parent.source_id,
                row.path,
                app_data_preview_directory(settings.database_url),
            )
            self.db.delete(row)
        self.db.flush()
        # an incremental scan only looks at files it already knows, so it can't prove a failed rebuild is fixed
        if _is_full_scan(parent):
            clear_reindex_error(self.db, parent.source_id, commit=False)
        return "completed"

    def enqueue_staged_server_extractions(
        self, agent_id: str, job_id: str, lease_token: str
    ) -> None:
        """Fan out a complete v3 on-server scan only after its final page is durable."""
        job = self._paged_scan_job(agent_id, job_id, lease_token)
        if job.processing_mode != "on_server":
            raise JobConflict("invalid server scan")
        final_page = self.db.scalar(
            select(AgentScanPage.id).where(
                AgentScanPage.job_id == job_id,
                AgentScanPage.is_final.is_(True),
            )
        )
        if final_page is None:
            raise JobConflict("complete manifest required")
        files = [
            {
                "path": entry.path,
                "size_bytes": entry.size_bytes,
                "modified_at": entry.modified_at_ns,
                "content_hash": entry.content_hash,
            }
            for entry in self.db.scalars(
                select(AgentScanEntry)
                .where(
                    AgentScanEntry.job_id == job_id,
                    AgentScanEntry.needs_processing.is_(True),
                )
                .order_by(AgentScanEntry.path)
            )
        ]
        AgentJobService(self.db).enqueue_extract_files(job, files)

    async def reconcile_completion(self, agent_id: str, job_id: str, lease_token: str) -> None:
        """Complete an on-agent scan after every durable v3 page has settled."""
        job = self._paged_scan_job(agent_id, job_id, lease_token)
        if job.processing_mode != "on_agent":
            raise JobConflict("invalid remote completion")
        final_page = self.db.scalar(
            select(AgentScanPage.id).where(
                AgentScanPage.job_id == job_id, AgentScanPage.is_final.is_(True)
            )
        )
        unsettled_page = self.db.scalar(
            select(AgentScanPage.id).where(
                AgentScanPage.job_id == job_id, AgentScanPage.settled_at.is_(None)
            )
        )
        if final_page is None or unsettled_page is not None:
            raise JobConflict("complete manifest required")
        current = set(
            self.db.scalars(select(AgentScanEntry.path).where(AgentScanEntry.job_id == job_id))
        )
        rows = list(
            self.db.scalars(select(IndexedFile).where(IndexedFile.source_id == job.source_id))
        )
        missing = [row for row in rows if row.path not in current]
        AgentJobService(self.db).complete_reconciled_scan(agent_id, job_id, lease_token)
        ids = [remote_document_id(job.source_id, row.path) for row in missing]
        confirmed_many = getattr(self.search_service, "delete_documents_confirmed", None)
        try:
            if ids and confirmed_many:
                await confirmed_many(ids)
            elif ids:
                for document_id in ids:
                    confirmed = getattr(self.search_service, "delete_document_confirmed", None)
                    await (
                        confirmed(document_id)
                        if confirmed
                        else self.search_service.delete_document(document_id)
                    )
        except BaseException:
            self.db.rollback()
            raise
        for row in missing:
            delete_preview(
                job.source_id,
                row.path,
                app_data_preview_directory(settings.database_url),
            )
            self.db.delete(row)
        self.db.flush()
        if _is_full_scan(job):
            self._settle_full_error(job)
