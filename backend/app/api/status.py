# Copyright (C) 2025 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""
Status and health API endpoints
Provides system health checks and per-source indexing status
"""
import asyncio
import logging
from typing import List

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..config import legacy_meili_mode
from ..db.database import get_db
from ..models import Source, User
from ..services.indexer import IndexingService
from ..services.scheduler import source_lock_held
from ..services.search import SearchService, meili_service
from ..services.index_rebuild import (
    index_empty_without_rebuild,
    index_upgrade_failure,
    rebuild_status,
    sources_waiting_for_agents,
)
from ..services.reindex_errors import reindex_errors
from .auth import require_admin, require_signed_in

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["status"])


def _with_run_state(source, source_status: dict, errors: dict) -> dict:
    """Add the live run flag and the last background failure. Shared by both status endpoints."""
    source_status["indexing"] = (
        getattr(source, "location_type", "local") != "agent" and source_lock_held(source.id)
    )
    source_status["last_reindex_error"] = errors.get(source.id)
    source_status["location_type"] = getattr(source, "location_type", None) or "local"
    return source_status


@router.get("/index-rebuild")
async def get_index_rebuild(
    db: Session = Depends(get_db), current_user: User = Depends(require_signed_in)
):
    """Whether the search index is being rebuilt. Read by every signed-in user for the banner."""
    return rebuild_status(db)


@router.get("/status")
async def get_status(db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """
    Get indexing status for all sources

    Returns comprehensive status for each configured source including:
    - Total files indexed
    - Successful/failed/skipped counts
    - Last indexed timestamp
    - Failed files with error messages

    Returns:
        List of per-source status objects
    """
    # Initialize indexing service
    indexing_service = IndexingService(db, meili_service)

    # Get all sources
    from sqlalchemy import select

    stmt = select(Source).order_by(Source.created_at.desc())
    sources = db.execute(stmt).scalars().all()

    # Get status for each source
    errors = reindex_errors(db)
    status_list = []
    for source in sources:
        try:
            status_list.append(
                _with_run_state(source, indexing_service.get_source_status(source.id), errors)
            )
        except Exception:
            logger.exception("Failed to get status for source %s", source.id)
            # Return partial status even if one fails, without exposing internals.
            status_list.append({
                "source_id": source.id,
                "source_name": source.name,
                "error": "Status unavailable",
            })

    return {
        "sources": status_list,
        "legacy_mode": legacy_meili_mode(),
        "index_empty_without_rebuild": await index_empty_without_rebuild(db, meili_service),
        "index_upgrade_failure": await asyncio.to_thread(index_upgrade_failure, meili_service),
        "waiting_for_agents": sources_waiting_for_agents(db),
    }


@router.get("/status/{source_id}")
async def get_source_status(source_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """
    Get detailed indexing status for a specific source

    Args:
        source_id: Source identifier

    Returns:
        Detailed status including:
        - source_id: Source identifier
        - source_name: Source name
        - total_files: Total number of indexed files
        - successful: Successfully indexed files
        - failed: Failed files count
        - skipped: Skipped files count
        - last_indexed_at: Last indexing timestamp
        - failed_files: List of failed files with error messages (up to 50)

    Raises:
        404: Source not found
    """
    from fastapi import HTTPException, status

    # Initialize indexing service
    indexing_service = IndexingService(db, meili_service)

    try:
        source_status = indexing_service.get_source_status(source_id)
        source = db.get(Source, source_id)
        return _with_run_state(source, source_status, reindex_errors(db))
    except ValueError as e:
        # Source not found
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Failed to get status for source {source_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An internal error occurred while retrieving source status"
        )
