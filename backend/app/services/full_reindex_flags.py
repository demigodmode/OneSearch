# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Per-source flag that makes the next local scan a full reindex.

A rebuild that fails on a local source (say its NAS mount was offline) has already
given up on the old documents without replacing them. An incremental scan would
skip every unchanged file and report success, so the flag keeps scans full until
one of them completes. Stored in app settings like reindex_errors, one row per source.
"""
import json
import logging
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..models import AppSetting

logger = logging.getLogger(__name__)

KEY_PREFIX = "needs_full_reindex:"


def _key(source_id: str) -> str:
    return KEY_PREFIX + source_id


def needs_full_reindex(db: Session, source_id: str) -> bool:
    row = db.execute(select(AppSetting.key).where(AppSetting.key == _key(source_id))).first()
    return row is not None


def mark_needs_full_reindex(db: Session, source_id: str) -> None:
    """Require a full reindex next time. Never raises, it runs inside an error handler."""
    value = json.dumps({"at": datetime.now(UTC).isoformat()})
    try:
        db.execute(
            sqlite_insert(AppSetting)
            .values(key=_key(source_id), value=value)
            .on_conflict_do_nothing(index_elements=["key"])
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not save the full reindex requirement for source '%s'", source_id)


def clear_needs_full_reindex(db: Session, source_id: str, *, commit: bool = True) -> None:
    """Drop the requirement. Only call this after a full run has completed.

    Errors propagate: the caller's run must not look finished if this write failed.
    """
    db.execute(delete(AppSetting).where(AppSetting.key == _key(source_id)))
    if commit:
        db.commit()
