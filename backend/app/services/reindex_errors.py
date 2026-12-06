# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Last background reindex failure per local source, so the Status page can show it.

Kept in app settings instead of a column on sources, so 1.8.x can still start on
this database after a downgrade. Each source has its own row, so recording and
clearing different sources never rewrite the same value.
"""
import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..models import AppSetting

logger = logging.getLogger(__name__)

KEY_PREFIX = "reindex_error:"
# one shared JSON row from an unreleased build, dropped whenever we touch the store
LEGACY_KEY = "reindex_errors"
MAX_MESSAGE_CHARS = 500


def _key(source_id: str) -> str:
    return KEY_PREFIX + source_id


def reindex_errors(db: Session) -> dict[str, dict[str, Any]]:
    rows = db.execute(
        select(AppSetting.key, AppSetting.value).where(
            AppSetting.key.startswith(KEY_PREFIX, autoescape=True)
        )
    ).all()
    errors = {}
    for key, value in rows:
        try:
            entry = json.loads(value)
        except ValueError:
            continue
        if isinstance(entry, dict):
            errors[key[len(KEY_PREFIX):]] = entry
    return errors


def _drop_legacy_row(db: Session) -> None:
    db.execute(delete(AppSetting).where(AppSetting.key == LEGACY_KEY))


def record_reindex_error(
    db: Session, source_id: str, error: BaseException, *, commit: bool = True
) -> None:
    """Remember why the last reindex of a source failed. Never raises.

    With commit=False the caller's transaction owns the write, like clear_reindex_error.
    """
    message = str(error) or type(error).__name__
    value = json.dumps(
        {
            "message": message[:MAX_MESSAGE_CHARS],
            "at": datetime.now(timezone.utc).isoformat(),
        }
    )
    try:
        db.execute(
            sqlite_insert(AppSetting)
            .values(key=_key(source_id), value=value)
            .on_conflict_do_update(index_elements=["key"], set_={"value": value})
        )
        _drop_legacy_row(db)
        if commit:
            db.commit()
    except Exception:
        if commit:
            db.rollback()
        logger.exception("Could not save the reindex error for source '%s'", source_id)


def clear_reindex_error(db: Session, source_id: str, *, commit: bool = True) -> None:
    """Forget an earlier failure once a reindex of the source succeeds. Never raises.

    With commit=False the caller's transaction still owns the write, so it lands
    together with the job completion it belongs to.
    """
    try:
        db.execute(delete(AppSetting).where(AppSetting.key == _key(source_id)))
        _drop_legacy_row(db)
        if commit:
            db.commit()
    except Exception:
        # inside the caller's transaction a rollback would undo their work too
        if commit:
            db.rollback()
        logger.exception("Could not clear the reindex error for source '%s'", source_id)
