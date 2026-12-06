# Copyright (C) 2026 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""Last background reindex failure per local source, so the Status page can show it.

Kept in app settings instead of a column on sources, so 1.8.x can still start on
this database after a downgrade.
"""
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from ..models import AppSetting

logger = logging.getLogger(__name__)

KEY = "reindex_errors"
MAX_MESSAGE_CHARS = 500

# several reindex threads can finish at once, and each rewrites the whole row
_write_lock = threading.Lock()


def reindex_errors(db: Session) -> dict[str, dict[str, Any]]:
    row = db.get(AppSetting, KEY)
    if row is None:
        return {}
    try:
        errors = json.loads(row.value)
    except ValueError:
        return {}
    return errors if isinstance(errors, dict) else {}


def _save(db: Session, errors: dict[str, dict[str, Any]], *, commit: bool = True) -> None:
    row = db.get(AppSetting, KEY)
    if row is None:
        db.add(AppSetting(key=KEY, value=json.dumps(errors)))
    else:
        row.value = json.dumps(errors)
    if commit:
        db.commit()


def record_reindex_error(db: Session, source_id: str, error: BaseException) -> None:
    """Remember why the last reindex of a source failed. Never raises."""
    message = str(error) or type(error).__name__
    try:
        with _write_lock:
            db.expire_all()
            errors = reindex_errors(db)
            errors[source_id] = {
                "message": message[:MAX_MESSAGE_CHARS],
                "at": datetime.now(timezone.utc).isoformat(),
            }
            _save(db, errors)
    except Exception:
        db.rollback()
        logger.exception("Could not save the reindex error for source '%s'", source_id)


def clear_reindex_error(db: Session, source_id: str, *, commit: bool = True) -> None:
    """Forget an earlier failure once a reindex of the source succeeds. Never raises.

    With commit=False the caller's transaction still owns the write, so it lands
    together with the job completion it belongs to.
    """
    try:
        with _write_lock:
            if commit:
                db.expire_all()
            errors = reindex_errors(db)
            if errors.pop(source_id, None) is not None:
                _save(db, errors, commit=commit)
    except Exception:
        # inside the caller's transaction a rollback would undo their work too
        if commit:
            db.rollback()
        logger.exception("Could not clear the reindex error for source '%s'", source_id)
