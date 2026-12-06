# Copyright (C) 2025 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""
Meilisearch client wrapper and document indexing
"""

import asyncio
import logging
import threading
import time
from typing import Any

import meilisearch
from meilisearch.client import Client
from meilisearch.index import Index

from ..config import settings

logger = logging.getLogger(__name__)

# Document schema constants
INDEX_NAME = "documents"
# Order matters to ranking: a match in an earlier field counts for more.
SEARCHABLE_FIELDS = [
    "content",
    "basename",
    "path",
    "title",
    "metadata_terms",
]
FILTERABLE_FIELDS = ["source_id", "type", "extension", "modified_at"]
SORTABLE_FIELDS = ["modified_at", "size_bytes", "basename"]

# Health probes must answer fast enough for the container healthcheck (10s).
HEALTH_TIMEOUT_SECONDS = 5
# Searches, task polling and batch indexing requests share this budget.
REQUEST_TIMEOUT_SECONDS = 30
# Local indexing waits on whole batches, and a big batch on a busy engine can take minutes.
INDEX_TASK_WAIT_MS = 5 * 60 * 1000
# A request that finds no index retries the connection, but not more often than this.
RECONNECT_COOLDOWN_SECONDS = 10


class IndexTaskFailedError(RuntimeError):
    """Meilisearch finished the task and did not apply it. Anything a timeout or
    transport error leaves unknown is a plain exception, not this one."""


def _engine_error(result: Any) -> str:
    """The message Meilisearch put on a failed task, so the Status page can say why."""
    error = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
    message = error.get("message") if isinstance(error, dict) else getattr(error, "message", None)
    return str(message or "no error message from Meilisearch")


class MeilisearchService:
    """
    Meilisearch client wrapper for OneSearch

    Handles connection, index management, and search operations
    """

    def __init__(self):
        """Initialize Meilisearch client"""
        self.client: Client | None = None
        self.health_client: Client | None = None
        self.index: Index | None = None
        self._last_failed_connect: float | None = None
        # requests that arrive during a first connect wait here and use its result
        self._connect_lock = threading.Lock()

    def connect(self) -> bool:
        """
        Connect to Meilisearch and initialize index

        Returns:
            bool: True if connection successful
        """
        try:
            self.client = Client(
                settings.meili_url, settings.meili_master_key, timeout=REQUEST_TIMEOUT_SECONDS
            )
            self.health_client = Client(
                settings.meili_url, settings.meili_master_key, timeout=HEALTH_TIMEOUT_SECONDS
            )

            # Test connection
            self.client.health()

            # Try to get existing index, or create it if it doesn't exist
            try:
                self.index = self.client.get_index(INDEX_NAME)
                logger.info(f"Found existing index '{INDEX_NAME}'")
            except Exception:
                # Index doesn't exist, create it
                logger.info(f"Creating index '{INDEX_NAME}'...")
                task = self.client.create_index(INDEX_NAME, {"primaryKey": "id"})
                # Wait for index creation to complete
                self.client.wait_for_task(task.task_uid, timeout_in_ms=30000)
                self.index = self.client.get_index(INDEX_NAME)
                logger.info(f"Created index '{INDEX_NAME}'")

            # Configure index settings
            self._configure_index()

            logger.info(f"Connected to Meilisearch at {settings.meili_url}")
            return True

        except Exception as e:
            logger.error(f"Failed to connect to Meilisearch: {e}")
            return False

    async def _ensure_index(self) -> None:
        """
        Connect on first use if the startup connection never got through. A fresh install
        has nothing to rebuild, so nothing else would retry it. Raises if still unavailable.
        """
        if self.index is None:
            await asyncio.to_thread(self._connect_on_first_use)
        if self.index is None:
            raise RuntimeError("Index not initialized")

    def _connect_on_first_use(self) -> None:
        with self._connect_lock:
            if self.index is not None:
                return
            last = self._last_failed_connect
            if last is not None and time.monotonic() - last < RECONNECT_COOLDOWN_SECONDS:
                return
            # the cooldown only starts once an attempt has actually failed
            if not self.connect():
                self._last_failed_connect = time.monotonic()

    def _configure_index(self):
        """Configure index settings (searchable, filterable fields)"""
        if not self.index:
            return

        try:
            # Update searchable attributes
            self.index.update_searchable_attributes(SEARCHABLE_FIELDS)

            # Update filterable attributes
            self.index.update_filterable_attributes(FILTERABLE_FIELDS)

            # Update sortable attributes
            self.index.update_sortable_attributes(SORTABLE_FIELDS)

            # Configure ranking rules
            self.index.update_ranking_rules(
                ["words", "typo", "proximity", "attribute", "sort", "exactness"]
            )

            logger.info(f"Index '{INDEX_NAME}' configured successfully")

        except Exception as e:
            logger.warning(f"Failed to configure index: {e}")

    def index_generation(self) -> str | None:
        """Meilisearch's createdAt for the index. It changes when the index is recreated."""
        if self.client is None or self.index is None:
            return None
        try:
            created = self.client.get_raw_index(INDEX_NAME).get("createdAt")
        except Exception:
            logger.warning("Could not read the search index's creation time")
            return None
        return created or None

    def health_check(self) -> dict[str, Any]:
        """
        Check Meilisearch health and return status

        Returns:
            dict: Health status information
        """
        try:
            if not self.health_client:
                return {"status": "disconnected", "error": "Client not initialized"}

            health = self.health_client.health()
            stats = self.health_client.index(INDEX_NAME).get_stats() if self.index else None

            # Handle both dict and object responses from meilisearch client
            health_status = (
                health.get("status", "unknown")
                if isinstance(health, dict)
                else getattr(health, "status", "available")
            )

            doc_count = 0
            is_indexing = False
            if stats:
                doc_count = (
                    stats.get("numberOfDocuments", 0)
                    if isinstance(stats, dict)
                    else getattr(stats, "number_of_documents", 0)
                )
                is_indexing = (
                    stats.get("isIndexing", False)
                    if isinstance(stats, dict)
                    else getattr(stats, "is_indexing", False)
                )

            return {
                "status": health_status,
                "index": INDEX_NAME,
                "document_count": doc_count,
                "is_indexing": is_indexing,
            }

        except Exception:
            logger.exception("Meilisearch health check failed")
            return {"status": "error", "error": "Meilisearch health check failed"}

    async def index_documents(self, documents: list[Any]) -> dict[str, Any]:
        """
        Index multiple documents in Meilisearch (runs in thread pool)

        Args:
            documents: List of Document objects or dictionaries

        Returns:
            dict: Task information from Meilisearch
        """
        await self._ensure_index()

        try:
            # Convert Document objects to dicts if needed
            doc_dicts = []
            for doc in documents:
                if hasattr(doc, "model_dump"):  # Pydantic model
                    doc_dicts.append(doc.model_dump(mode="json"))
                elif isinstance(doc, dict):
                    doc_dicts.append(doc)
                else:
                    raise ValueError(f"Invalid document type: {type(doc)}")

            # Run blocking HTTP call in thread pool
            task = await asyncio.to_thread(self.index.add_documents, doc_dicts)
            logger.info(f"Indexed {len(doc_dicts)} documents, task: {task.task_uid}")
            return task.__dict__

        except Exception as e:
            logger.error(f"Failed to index documents: {e}")
            raise

    async def index_documents_confirmed(
        self, documents: list[Any], timeout_ms: int = 30000
    ) -> dict[str, Any]:
        """Wait for the queued Meili task to succeed. Raises with the engine's reason if it didn't."""
        task = await self.index_documents(documents)
        task_id = task.get("task_uid") or task.get("taskUid")
        if task_id is None:
            raise RuntimeError("index task confirmation unavailable")
        await self.wait_for_index_task(task_id, timeout_ms=timeout_ms)
        return task

    async def wait_for_index_task(self, task_uid: int, timeout_ms: int = 30000) -> None:
        """Wait for a document task that was already submitted. Raises with the engine's reason on failure."""
        if self.client is None:
            raise RuntimeError("index task confirmation unavailable")
        result = await asyncio.to_thread(self.client.wait_for_task, task_uid, timeout_in_ms=timeout_ms)
        status = (
            result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
        )
        if status != "succeeded":
            raise IndexTaskFailedError(f"Meilisearch indexing task failed: {_engine_error(result)}")

    async def delete_document(self, document_id: str) -> dict[str, Any]:
        """
        Delete a document from the index (runs in thread pool)

        Args:
            document_id: Document ID to delete

        Returns:
            dict: Task information
        """
        await self._ensure_index()

        try:
            # Run blocking HTTP call in thread pool
            task = await asyncio.to_thread(self.index.delete_document, document_id)
            logger.info(f"Deleted document {document_id}")
            return task.__dict__

        except Exception as e:
            logger.error(f"Failed to delete document {document_id}: {e}")
            raise

    async def delete_document_confirmed(self, document_id: str) -> dict[str, Any]:
        task = await self.delete_document(document_id)
        task_id = task.get("task_uid") or task.get("taskUid")
        if task_id is None or self.client is None:
            raise RuntimeError("delete task confirmation unavailable")
        result = await asyncio.to_thread(self.client.wait_for_task, task_id, timeout_in_ms=30000)
        status = (
            result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
        )
        if status != "succeeded":
            raise RuntimeError("Meilisearch delete task failed")
        return task

    async def delete_documents_confirmed(self, document_ids: list[str]) -> dict[str, Any]:
        await self._ensure_index()
        task = await asyncio.to_thread(self.index.delete_documents, document_ids)
        task_id = (
            task.get("task_uid") if isinstance(task, dict) else getattr(task, "task_uid", None)
        )
        task_id = task_id or (task.get("taskUid") if isinstance(task, dict) else None)
        if task_id is None or self.client is None:
            raise RuntimeError("delete task confirmation unavailable")
        result = await asyncio.to_thread(self.client.wait_for_task, task_id, timeout_in_ms=30000)
        if (
            result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
        ) != "succeeded":
            raise RuntimeError("Meilisearch delete task failed")
        return task

    async def delete_documents_by_filter(self, filter_str: str) -> dict[str, Any]:
        """
        Delete documents matching a filter (runs in thread pool)

        Args:
            filter_str: Meilisearch filter string (e.g., "source_id = 'source1'")

        Returns:
            dict: Task information
        """
        await self._ensure_index()

        try:
            # Run blocking HTTP call in thread pool
            task = await asyncio.to_thread(self.index.delete_documents, filter=filter_str)
            logger.info(f"Deleted documents with filter: {filter_str}")
            return task.__dict__

        except Exception as e:
            logger.error(f"Failed to delete documents: {e}")
            raise

    async def delete_documents_by_filter_confirmed(
        self, filter_str: str, timeout_ms: int = 30000
    ) -> dict[str, Any]:
        """Submit a filtered delete and WAIT for the task to succeed. Raises on failure."""
        await self._ensure_index()
        task = await asyncio.to_thread(self.index.delete_documents, filter=filter_str)
        if isinstance(task, dict):
            task_id = task.get("task_uid")
        else:
            task_id = getattr(task, "task_uid", None)
        result = await asyncio.to_thread(self.client.wait_for_task, task_id, timeout_in_ms=timeout_ms)
        status_val = getattr(result, "status", None) or (
            result.get("status") if isinstance(result, dict) else None
        )
        if status_val != "succeeded":
            raise RuntimeError(
                f"Meilisearch delete task did not succeed: {status_val} ({_engine_error(result)})"
            )
        return result.__dict__ if hasattr(result, "__dict__") else dict(result)

    async def get_document(self, document_id: str) -> dict[str, Any] | None:
        """
        Get a single document by ID (runs in thread pool)

        Args:
            document_id: Document ID to retrieve

        Returns:
            dict: Document data or None if not found
        """
        await self._ensure_index()

        try:
            # Run blocking HTTP call in thread pool
            document = await asyncio.to_thread(self.index.get_document, document_id)
            return document
        except meilisearch.errors.MeilisearchApiError as e:
            if "document_not_found" in str(e).lower() or e.code == "document_not_found":
                return None
            raise
        except Exception as e:
            logger.error(f"Failed to get document {document_id}: {e}")
            raise

    async def search(
        self,
        query: str,
        filters: list[str] | None = None,
        limit: int = 20,
        offset: int = 0,
        sort: str | None = None,
        crop_length: int = 200,
    ) -> dict[str, Any]:
        """
        Search documents (runs blocking Meilisearch HTTP call in thread pool)

        Args:
            query: Search query string
            filters: Optional list of Meilisearch filter strings (safer than single string)
            limit: Number of results to return
            offset: Pagination offset
            sort: Optional sort field (e.g. 'modified_at:desc')
            crop_length: Snippet crop length for highlighted content

        Returns:
            dict: Search results with hits, query time, etc.
        """
        await self._ensure_index()

        try:
            opts: dict[str, Any] = {
                "filter": filters,
                "limit": limit,
                "offset": offset,
                "attributesToHighlight": ["content"],
                "highlightPreTag": "<mark>",
                "highlightPostTag": "</mark>",
                "cropLength": crop_length,
                "showRankingScore": True,
            }
            if sort:
                opts["sort"] = [sort]

            results = await asyncio.to_thread(
                self.index.search,
                query,
                opts,
            )

            return results

        except Exception as e:
            logger.error(f"Search failed: {e}")
            raise


# Type alias for compatibility
SearchService = MeilisearchService

# Global Meilisearch service instance
meili_service = MeilisearchService()
