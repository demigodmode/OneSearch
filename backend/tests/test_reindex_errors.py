import threading
import time

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.models import AppSetting, Base
from app.services.reindex_errors import clear_reindex_error, record_reindex_error, reindex_errors


@pytest.fixture
def make_session(tmp_path):
    # a real file, so two sessions really contend for SQLite's writer lock
    engine = create_engine(f"sqlite:///{tmp_path / 'errors.db'}", connect_args={"timeout": 5})
    Base.metadata.create_all(engine)
    yield sessionmaker(autocommit=False, autoflush=False, bind=engine)
    engine.dispose()


def test_recording_one_source_while_another_clears_it_keeps_both(make_session):
    seed = make_session()
    record_reindex_error(seed, "docs", RuntimeError("docs share went away"))
    record_reindex_error(seed, "photos", RuntimeError("photos share went away"))
    seed.close()

    remote_completion = make_session()
    local_failure = make_session()
    # the remote job holds the writer lock until its own commit
    clear_reindex_error(remote_completion, "docs", commit=False)

    writer = threading.Thread(
        target=record_reindex_error,
        args=(local_failure, "photos", RuntimeError("photos is still broken")),
    )
    writer.start()
    time.sleep(0.3)
    remote_completion.commit()
    writer.join(10)
    assert not writer.is_alive()

    reader = make_session()
    errors = reindex_errors(reader)
    assert "docs" not in errors
    assert errors["photos"]["message"] == "photos is still broken"


def test_rolled_back_remote_job_keeps_the_old_error(make_session):
    seed = make_session()
    record_reindex_error(seed, "docs", RuntimeError("docs share went away"))
    seed.close()

    job = make_session()
    clear_reindex_error(job, "docs", commit=False)
    job.rollback()

    assert reindex_errors(make_session())["docs"]["message"] == "docs share went away"


def test_each_source_has_its_own_row(make_session):
    session = make_session()
    record_reindex_error(session, "docs", RuntimeError("a"))
    record_reindex_error(session, "photos", RuntimeError("b"))
    session.commit()

    keys = set(session.scalars(select(AppSetting.key)))
    assert {"reindex_error:docs", "reindex_error:photos"} <= keys
    assert "reindex_errors" not in keys


def test_leftover_single_json_row_is_deleted(make_session):
    session = make_session()
    session.add(AppSetting(key="reindex_errors", value='{"docs": {"message": "old", "at": "x"}}'))
    session.commit()

    clear_reindex_error(session, "docs")

    assert session.get(AppSetting, "reindex_errors") is None
    assert reindex_errors(session) == {}
