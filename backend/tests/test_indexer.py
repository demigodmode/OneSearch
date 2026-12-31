# Copyright (C) 2025 demigodmode
# SPDX-License-Identifier: AGPL-3.0-only

"""
Tests for indexing service
"""
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.extractors import ImageExtractor
from app.models import AppSetting, Base, IndexedFile, Source
from app.schemas import Document
from app.services.indexer import IndexingService, IndexingStats, document_id_for_path
from app.services.search import IndexTaskFailedError


@pytest.fixture
def db_session():
    """Create in-memory database session for testing"""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    session = SessionLocal()

    yield session

    session.close()


@pytest.fixture
def mock_search_service():
    """Create mock search service"""
    service = Mock()
    service.index_documents = AsyncMock(return_value={"task_uid": "test123"})
    service.index_documents_confirmed = AsyncMock(return_value={"task_uid": "test123"})
    service.wait_for_index_task = AsyncMock(return_value=None)
    service.delete_document = AsyncMock(return_value={"task_uid": "test456"})
    service.delete_documents_confirmed = AsyncMock(return_value={"task_uid": "test789"})
    service.delete_documents_by_filter_confirmed = AsyncMock(return_value={"status": "succeeded"})
    return service


@pytest.fixture
def test_source(db_session):
    """Create test source in database"""
    source = Source(
        id="test_source",
        name="Test Source",
        root_path="/tmp/test",
        include_patterns=json.dumps(["**/*.txt"]),
        exclude_patterns=json.dumps([])
    )
    db_session.add(source)
    db_session.commit()
    return source


@pytest.fixture
def test_directory():
    """Create test directory with sample files"""
    with TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # Create test files
        (tmp_path / "file1.txt").write_text("Content of file 1")
        (tmp_path / "file2.txt").write_text("Content of file 2")
        (tmp_path / "file3.md").write_text("# Markdown file")

        yield tmp_path


class TestIndexingStats:
    """Tests for IndexingStats"""

    def test_initial_state(self):
        """Test initial state of stats"""
        stats = IndexingStats()

        assert stats.total_scanned == 0
        assert stats.new_files == 0
        assert stats.modified_files == 0
        assert stats.successful == 0
        assert stats.failed == 0

    def test_to_dict(self):
        """Test conversion to dictionary"""
        stats = IndexingStats()
        stats.total_scanned = 10
        stats.successful = 8
        stats.failed = 2

        data = stats.to_dict()

        assert data["total_scanned"] == 10
        assert data["successful"] == 8
        assert data["failed"] == 2
        assert "errors" in data


class TestIndexingService:
    """Tests for IndexingService"""

    @pytest.mark.asyncio
    async def test_index_source_not_found(self, db_session, mock_search_service):
        """Test indexing with nonexistent source"""
        service = IndexingService(db_session, mock_search_service)

        with pytest.raises(ValueError, match="Source not found"):
            await service.index_source("nonexistent")

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_extract_document_passes_raw_metadata_mode_to_image_extractor(self, db_session, mock_search_service, test_directory, monkeypatch):
        db_session.add(AppSetting(key="raw_metadata_mode", value="off"))
        db_session.commit()
        raw_file = test_directory / "photo.NEF"
        raw_file.write_bytes(b"raw")
        seen = {}
        original_extract = ImageExtractor.extract

        def tracking_extract(self, file_path):
            seen["raw_metadata_mode"] = self.raw_metadata_mode
            return original_extract(self, file_path)

        monkeypatch.setattr(ImageExtractor, "extract", tracking_extract)
        service = IndexingService(db_session, mock_search_service)

        await service._extract_document(str(raw_file), "test_source", "Test Source")

        assert seen["raw_metadata_mode"] == "off"

    @pytest.mark.asyncio
    async def test_check_needs_indexing_new_file(self, db_session, test_directory):
        """Test checking if new file needs indexing"""
        service = IndexingService(db_session, Mock())

        file_path = str(test_directory / "file1.txt")
        needs_indexing, reason = service._check_needs_indexing(file_path, {})

        assert needs_indexing is True
        assert reason == "new"

    @pytest.mark.asyncio
    async def test_check_needs_indexing_unchanged_file(self, db_session, test_directory):
        """Test checking if unchanged file needs indexing"""
        service = IndexingService(db_session, Mock())

        file_path = str(test_directory / "file1.txt")
        path = Path(file_path)
        stat = path.stat()

        # Create indexed file record with same size and mtime
        indexed_file = IndexedFile(
            source_id="test_source",
            path=file_path,
            size_bytes=stat.st_size,
            modified_at=datetime.fromtimestamp(stat.st_mtime),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="success"
        )

        indexed_files_map = {file_path: indexed_file}
        needs_indexing, reason = service._check_needs_indexing(
            file_path, indexed_files_map
        )

        assert needs_indexing is False
        assert reason is None

    @pytest.mark.asyncio
    async def test_check_needs_indexing_modified_file(self, db_session, test_directory):
        """Test checking if modified file needs indexing"""
        service = IndexingService(db_session, Mock())

        file_path = str(test_directory / "file1.txt")

        # Create indexed file record with different size
        indexed_file = IndexedFile(
            source_id="test_source",
            path=file_path,
            size_bytes=999,  # Different from actual size
            modified_at=datetime.fromtimestamp(0),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="success"
        )

        indexed_files_map = {file_path: indexed_file}
        needs_indexing, reason = service._check_needs_indexing(
            file_path, indexed_files_map
        )

        assert needs_indexing is True
        assert reason == "modified"

    @pytest.mark.asyncio
    async def test_update_indexed_file_new(self, db_session, test_source):
        """Test creating new indexed file record"""
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "test.txt"
            file_path.write_text("test content")

            service._update_indexed_file(
                "test_source",
                str(file_path),
                status="success"
            )

            # Check record was created
            indexed_files = db_session.query(IndexedFile).all()
            assert len(indexed_files) == 1
            assert indexed_files[0].path == str(file_path)
            assert indexed_files[0].status == "success"

    @pytest.mark.asyncio
    async def test_update_indexed_file_existing(self, db_session, test_source):
        """Test updating existing indexed file record"""
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "test.txt"
            file_path.write_text("test content")

            # Create initial record
            indexed_file = IndexedFile(
                source_id="test_source",
                path=str(file_path),
                size_bytes=100,
                modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
                indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
                status="success"
            )
            db_session.add(indexed_file)
            db_session.commit()

            # Update with new status
            service._update_indexed_file(
                "test_source",
                str(file_path),
                status="failed",
                error="Test error"
            )

            # Check record was updated
            updated = db_session.query(IndexedFile).filter_by(
                source_id="test_source",
                path=str(file_path)
            ).first()

            assert updated.status == "failed"
            assert updated.error_message == "Test error"

    @pytest.mark.asyncio
    async def test_get_source_status(self, db_session, test_source):
        """Test getting source status"""
        service = IndexingService(db_session, Mock())

        # Add some indexed files
        indexed_file1 = IndexedFile(
            source_id="test_source",
            path="/tmp/file1.txt",
            size_bytes=100,
            modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="success"
        )
        indexed_file2 = IndexedFile(
            source_id="test_source",
            path="/tmp/file2.txt",
            size_bytes=200,
            modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="failed",
            error_message="Test error"
        )
        db_session.add_all([indexed_file1, indexed_file2])
        db_session.commit()

        # Get status
        status = service.get_source_status("test_source")

        assert status["source_id"] == "test_source"
        assert status["source_name"] == "Test Source"
        assert status["total_files"] == 2
        assert status["successful"] == 1
        assert status["failed"] == 1
        assert len(status["failed_files"]) == 1

    @pytest.mark.asyncio
    async def test_extract_document_unsupported_type_creates_metadata_only_document(self, db_session):
        """Unsupported files should become metadata-only documents by default."""
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "test.unsupported"
            file_path.write_text("test content")

            doc = await service._extract_document(
                str(file_path),
                "test_source",
                "Test Source"
            )

            assert doc is not None
            assert doc.type == "file"
            assert doc.basename == "test.unsupported"
            assert doc.extension == "unsupported"
            assert "test.unsupported" in doc.content
            assert str(file_path.absolute()) in doc.content
            assert "Test Source" in doc.content
            assert doc.metadata["metadata_only"] is True
            assert doc.metadata["unsupported_extension"] is True

    @pytest.mark.asyncio
    async def test_extract_document_large_unsupported_file_is_metadata_only(self, db_session):
        """Large unsupported files should still index metadata without reading content."""
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "large-archive.unsupported"
            with open(file_path, "wb") as f:
                f.seek((11 * 1024 * 1024) - 1)
                f.write(b"0")

            doc = await service._extract_document(
                str(file_path),
                "test_source",
                "Test Source"
            )

            assert doc is not None
            assert doc.type == "file"
            assert doc.basename == "large-archive.unsupported"
            assert doc.size_bytes == 11 * 1024 * 1024
            assert doc.metadata["metadata_only"] is True

    @pytest.mark.asyncio
    async def test_extract_document_media_metadata_mode_off_uses_metadata_only(self, db_session, monkeypatch):
        """Media extractor should receive backend media metadata setting from indexer."""
        db_session.add(AppSetting(key="media_metadata_mode", value="off"))
        db_session.commit()
        service = IndexingService(db_session, Mock())
        called = False

        def fake_run(*args, **kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr("app.extractors.media.subprocess.run", fake_run)

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "song.mp3"
            file_path.write_bytes(b"fake media")

            doc = await service._extract_document(
                str(file_path),
                "test_source",
                "Test Source"
            )

            assert called is False
            assert doc is not None
            assert doc.type == "media"
            assert doc.metadata["metadata_only"] is True
            assert doc.metadata["media_metadata_mode"] == "off"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filename", ["large.md", "large.rtf", "large.srt"])
    async def test_extract_document_applies_text_limit_to_text_family_extractors(self, db_session, filename):
        """Markdown, RTF, and subtitles should use the runtime text size limit."""
        db_session.add(AppSetting(key="max_text_file_size_mb", value="1"))
        db_session.commit()
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / filename
            with file_path.open("wb") as f:
                f.seek((2 * 1024 * 1024) - 1)
                f.write(b"0")

            with pytest.raises(ValueError, match="File too large"):
                await service._extract_document(str(file_path), "test_source", "Test Source")

    @pytest.mark.asyncio
    async def test_extract_document_applies_epub_and_comic_limits_separately(self, db_session):
        """EPUB and CBZ extractors should receive separate backend size limits."""
        db_session.add_all([
            AppSetting(key="epub_extraction_max_size_mb", value="1"),
            AppSetting(key="comic_extraction_max_size_mb", value="3"),
        ])
        db_session.commit()
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            epub_path = Path(tmp) / "large.epub"
            comic_path = Path(tmp) / "large.cbz"
            for file_path in [epub_path, comic_path]:
                with file_path.open("wb") as f:
                    f.seek((2 * 1024 * 1024) - 1)
                    f.write(b"0")

            with pytest.raises(ValueError, match="File too large"):
                await service._extract_document(str(epub_path), "test_source", "Test Source")

            comic_doc = await service._extract_document(str(comic_path), "test_source", "Test Source")
            assert comic_doc is not None
            assert comic_doc.type == "comic"
            assert comic_doc.metadata["metadata_only"] is True
            assert "File is not a zip file" in comic_doc.metadata["extraction_error"]

    @pytest.mark.asyncio
    async def test_extract_document_unsupported_type_respects_skip_policy(self, db_session):
        """Unsupported files should still be skipped when the policy is skip."""
        db_session.add(AppSetting(key="unsupported_file_policy", value="skip"))
        db_session.commit()
        service = IndexingService(db_session, Mock())

        with TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "test.unsupported"
            file_path.write_text("test content")

            doc = await service._extract_document(
                str(file_path),
                "test_source",
                "Test Source"
            )

            assert doc is None

    @pytest.mark.asyncio
    async def test_update_indexed_file_missing_file(self, db_session, test_source):
        """Test handling of files that disappear during indexing"""
        service = IndexingService(db_session, Mock())

        # Try to update a file that doesn't exist
        service._update_indexed_file(
            "test_source",
            "/nonexistent/file.txt",
            status="success"
        )

        # Should create record with failed status
        indexed_file = db_session.query(IndexedFile).filter_by(
            source_id="test_source",
            path="/nonexistent/file.txt"
        ).first()

        assert indexed_file is not None
        assert indexed_file.status == "failed"
        assert "File not found" in indexed_file.error_message
        assert indexed_file.size_bytes == 0

    @pytest.mark.asyncio
    async def test_full_reindex_missing_root_does_not_clear_existing_index_state(self, db_session, mock_search_service):
        """Full reindex should fail before clearing data when the source path is missing."""
        source = Source(
            id="missing_source",
            name="Missing Source",
            root_path="/definitely/missing/onesearch/path",
            include_patterns=json.dumps(["**/*.txt"]),
            exclude_patterns=json.dumps([]),
        )
        indexed_file = IndexedFile(
            source_id="missing_source",
            path="/definitely/missing/onesearch/path/file.txt",
            size_bytes=100,
            modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="success",
        )
        db_session.add_all([source, indexed_file])
        db_session.commit()

        service = IndexingService(db_session, mock_search_service)

        with pytest.raises(FileNotFoundError):
            await service.index_source("missing_source", full=True)

        mock_search_service.delete_documents_by_filter_confirmed.assert_not_awaited()
        remaining = db_session.query(IndexedFile).filter_by(source_id="missing_source").count()
        assert remaining == 1

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_index_source_handles_file_deleted_after_scan(
        self,
        mock_scanner_class,
        db_session,
        mock_search_service,
        test_directory
    ):
        """Files that disappear after scanning should not crash a live-source indexing run."""
        disappearing_file = test_directory / "gone.txt"
        disappearing_path = str(disappearing_file)
        disappearing_file.write_text("temporary content")
        indexed_file = IndexedFile(
            source_id="live_source",
            path=disappearing_path,
            size_bytes=disappearing_file.stat().st_size,
            modified_at=datetime.fromtimestamp(disappearing_file.stat().st_mtime),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status="success",
        )
        source = Source(
            id="live_source",
            name="Live Source",
            root_path=str(test_directory),
            include_patterns=json.dumps(["**/*.txt"]),
            exclude_patterns=json.dumps([])
        )
        db_session.add_all([source, indexed_file])
        db_session.commit()
        disappearing_file.unlink()
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [disappearing_path]
        mock_scanner_class.return_value = mock_scanner

        service = IndexingService(db_session, mock_search_service)
        stats = await service.index_source("live_source")

        assert stats.total_scanned == 1
        assert stats.failed == 0
        assert stats.deleted_files == 1
        mock_search_service.delete_documents_confirmed.assert_awaited_once()
        remaining = db_session.query(IndexedFile).filter_by(
            source_id="live_source",
            path=disappearing_path,
        ).first()
        assert remaining is None

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_index_source_indexes_unsupported_file_as_metadata_only(
        self,
        mock_scanner_class,
        db_session,
        mock_search_service,
        test_directory
    ):
        """Full indexing should count metadata-only fallback documents as successful."""
        unsupported_file = test_directory / "photo.rawish"
        unsupported_file.write_text("binary-ish test data")
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(unsupported_file)]
        mock_scanner_class.return_value = mock_scanner
        source = Source(
            id="metadata_source",
            name="Metadata Source",
            root_path=str(test_directory),
            include_patterns=json.dumps(["**/*"]),
            exclude_patterns=json.dumps([])
        )
        db_session.add(source)
        db_session.commit()

        service = IndexingService(db_session, mock_search_service)
        stats = await service.index_source("metadata_source")

        assert stats.total_scanned == 1
        assert stats.successful == 1
        assert stats.skipped == 0
        indexed_batch = mock_search_service.index_documents.call_args.args[0]
        assert indexed_batch[0].type == "file"
        assert indexed_batch[0].metadata["metadata_only"] is True
        indexed_file = db_session.query(IndexedFile).filter_by(
            source_id="metadata_source",
            path=str(unsupported_file),
        ).one()
        assert indexed_file.status == "success"

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_index_source_skips_unsupported_file_when_policy_is_skip(
        self,
        mock_scanner_class,
        db_session,
        mock_search_service,
        test_directory
    ):
        """Full indexing should keep old skipped behavior when configured."""
        db_session.add(AppSetting(key="unsupported_file_policy", value="skip"))
        unsupported_file = test_directory / "photo.rawish"
        unsupported_file.write_text("binary-ish test data")
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(unsupported_file)]
        mock_scanner_class.return_value = mock_scanner
        source = Source(
            id="skip_source",
            name="Skip Source",
            root_path=str(test_directory),
            include_patterns=json.dumps(["**/*"]),
            exclude_patterns=json.dumps([])
        )
        db_session.add(source)
        db_session.commit()

        service = IndexingService(db_session, mock_search_service)
        stats = await service.index_source("skip_source")

        assert stats.total_scanned == 1
        assert stats.successful == 0
        assert stats.skipped == 1
        mock_search_service.index_documents.assert_not_awaited()
        indexed_file = db_session.query(IndexedFile).filter_by(
            source_id="skip_source",
            path=str(unsupported_file),
        ).one()
        assert indexed_file.status == "skipped"
        assert indexed_file.error_message == "Unsupported file type"

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_index_source_full_flow(
        self,
        mock_scanner_class,
        db_session,
        mock_search_service,
        test_directory
    ):
        """Test full indexing flow"""
        # Setup mock scanner
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [
            str(test_directory / "file1.txt"),
            str(test_directory / "file2.txt"),
        ]
        mock_scanner_class.return_value = mock_scanner

        # Create source with proper root path
        source = Source(
            id="test_source2",
            name="Test Source 2",
            root_path=str(test_directory),
            include_patterns=json.dumps(["**/*.txt"]),
            exclude_patterns=json.dumps([])
        )
        db_session.add(source)
        db_session.commit()

        # Index the source
        service = IndexingService(db_session, mock_search_service)
        stats = await service.index_source("test_source2")

        # Verify stats
        assert stats.total_scanned == 2
        assert stats.new_files == 2
        assert stats.successful == 2
        assert stats.failed == 0

        # Verify documents were indexed
        assert mock_search_service.index_documents.called

        # Verify database records
        indexed_files = db_session.query(IndexedFile).filter_by(
            source_id="test_source2"
        ).all()
        assert len(indexed_files) == 2


class TestStaleDocumentCleanup:
    """A file that changed and now fails must not keep matching its old text"""

    @staticmethod
    def _source(db_session, source_id, root):
        source = Source(
            id=source_id,
            name="Stale Source",
            root_path=str(root),
            include_patterns=json.dumps(["**/*.txt"]),
            exclude_patterns=json.dumps([]),
        )
        db_session.add(source)
        db_session.commit()
        return source

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_modified_file_that_fails_removes_old_document(
        self, mock_scanner_class, db_session, mock_search_service
    ):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file_path = root / "notes.txt"
            file_path.write_text("ambergloam")
            self._source(db_session, "stale_src", root)
            mock_scanner = Mock()
            mock_scanner.scan.return_value = [str(file_path)]
            mock_scanner_class.return_value = mock_scanner

            service = IndexingService(db_session, mock_search_service)
            await service.index_source("stale_src")

            db_session.add(AppSetting(key="max_text_file_size_mb", value="1"))
            db_session.commit()
            file_path.write_text("x" * 2_400_000)
            mock_search_service.delete_document.reset_mock()

            stats = await service.index_source("stale_src")

            path_hash = hashlib.sha256(str(file_path).encode()).hexdigest()[:12]
            assert stats.failed == 1
            mock_search_service.delete_document.assert_awaited_once_with(f"stale_src--{path_hash}")
            record = db_session.query(IndexedFile).filter_by(source_id="stale_src").one()
            assert record.status == "failed"

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_first_index_failure_does_not_touch_search(
        self, mock_scanner_class, db_session, mock_search_service
    ):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file_path = root / "huge.txt"
            file_path.write_text("x" * 2_400_000)
            db_session.add(AppSetting(key="max_text_file_size_mb", value="1"))
            self._source(db_session, "fresh_src", root)
            mock_scanner = Mock()
            mock_scanner.scan.return_value = [str(file_path)]
            mock_scanner_class.return_value = mock_scanner

            stats = await IndexingService(db_session, mock_search_service).index_source("fresh_src")

            assert stats.failed == 1
            mock_search_service.delete_document.assert_not_awaited()

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_failed_stale_delete_does_not_abort_run(
        self, mock_scanner_class, db_session, mock_search_service
    ):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file_path = root / "notes.txt"
            file_path.write_text("ambergloam")
            self._source(db_session, "flaky_src", root)
            mock_scanner = Mock()
            mock_scanner.scan.return_value = [str(file_path)]
            mock_scanner_class.return_value = mock_scanner
            service = IndexingService(db_session, mock_search_service)
            await service.index_source("flaky_src")

            db_session.add(AppSetting(key="max_text_file_size_mb", value="1"))
            db_session.commit()
            file_path.write_text("x" * 2_400_000)
            mock_search_service.delete_document.side_effect = RuntimeError("meili down")

            stats = await service.index_source("flaky_src")

            assert stats.failed == 1
            assert stats.errors[0]["file"] == str(file_path)

    @pytest.mark.asyncio
    async def test_retry_failed_file_removes_old_document(self, db_session, mock_search_service):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file_path = root / "notes.txt"
            file_path.write_text("x" * 2_400_000)
            db_session.add(AppSetting(key="max_text_file_size_mb", value="1"))
            source = self._source(db_session, "retry_src", root)
            service = IndexingService(db_session, mock_search_service)

            result = await service.retry_failed_file(source, str(file_path))

            path_hash = hashlib.sha256(str(file_path).encode()).hexdigest()[:12]
            assert result == "failed"
            mock_search_service.delete_document.assert_awaited_once_with(f"retry_src--{path_hash}")


class TestOneBadDocument:
    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_document_that_cant_be_serialised_fails_only_that_file(
        self, mock_scanner_class, db_session, mock_search_service, monkeypatch
    ):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.txt"
            bad = root / "bad.txt"
            good.write_text("fine")
            bad.write_text("not fine")
            db_session.add(Source(
                id="mixed_src", name="Mixed", root_path=str(root),
                include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
            ))
            db_session.commit()
            mock_scanner = Mock()
            mock_scanner.scan.return_value = [str(good), str(bad)]
            mock_scanner_class.return_value = mock_scanner

            service = IndexingService(db_session, mock_search_service)
            real_extract = service._extract_document

            async def extract(file_path, source_id, source_name):
                doc = await real_extract(file_path, source_id, source_name)
                if file_path == str(bad):
                    doc.metadata["oops"] = object()
                return doc

            monkeypatch.setattr(service, "_extract_document", extract)

            stats = await service.index_source("mixed_src")

            assert stats.successful == 1
            assert stats.failed == 1
            indexed = [d for call in mock_search_service.index_documents.await_args_list for d in call.args[0]]
            assert [d.path for d in indexed] == [str(good)]
            statuses = {f.path: f.status for f in db_session.query(IndexedFile).filter_by(source_id="mixed_src")}
            assert statuses == {str(good): "success", str(bad): "failed"}


class TestConfirmedBatches:
    """Meilisearch accepts a task before it runs it, so a run only counts what the engine finished"""

    @pytest.mark.asyncio
    async def test_full_reindex_stops_when_the_reset_is_rejected(
        self, db_session, mock_search_service, test_directory
    ):
        mock_search_service.delete_documents_by_filter_confirmed.side_effect = RuntimeError(
            "Meilisearch delete task did not succeed: failed"
        )
        db_session.add(Source(
            id="reset_src", name="Reset", root_path=str(test_directory),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.add(IndexedFile(
            source_id="reset_src", path=str(test_directory / "file1.txt"), size_bytes=1,
            modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None), status="success",
        ))
        db_session.commit()

        with pytest.raises(RuntimeError, match="did not succeed"):
            await IndexingService(db_session, mock_search_service).index_source("reset_src", full=True)

        mock_search_service.index_documents.assert_not_awaited()
        # paths are kept (unconfirmed) so the next scan can still remove files deleted since
        statuses = [r.status for r in db_session.query(IndexedFile).filter_by(source_id="reset_src")]
        assert statuses == ["unconfirmed"]

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_batch_the_engine_fails_later_marks_its_files_failed(
        self, mock_scanner_class, db_session, mock_search_service, test_directory
    ):
        mock_search_service.wait_for_index_task.side_effect = IndexTaskFailedError(
            "Meilisearch indexing task failed: document is too big"
        )
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [
            str(test_directory / "file1.txt"),
            str(test_directory / "file2.txt"),
        ]
        mock_scanner_class.return_value = mock_scanner
        db_session.add(Source(
            id="batch_src", name="Batch", root_path=str(test_directory),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()

        stats = await IndexingService(db_session, mock_search_service).index_source("batch_src")

        assert stats.successful == 0
        assert stats.failed == 2
        records = db_session.query(IndexedFile).filter_by(source_id="batch_src").all()
        assert {r.status for r in records} == {"failed"}
        assert all("document is too big" in r.error_message for r in records)
        removed = mock_search_service.delete_documents_confirmed.await_args.args[0]
        assert len(removed) == 2 and all(doc_id.startswith("batch_src--") for doc_id in removed)


class TestRollingWindow:
    """Batches are submitted without waiting. Only the oldest task is waited for when the window is full."""

    @staticmethod
    def _files(root, names):
        for name in names:
            (root / name).write_text(f"text of {name}")
        return [str(root / name) for name in names]

    @staticmethod
    def _service_with_uids(mock_search_service):
        uids = iter(range(1, 100))
        mock_search_service.index_documents.side_effect = lambda docs: {"task_uid": next(uids)}
        return mock_search_service

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_several_batches_go_out_before_the_first_wait(
        self, mock_scanner_class, db_session, mock_search_service, monkeypatch
    ):
        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = self._files(root, ["a.txt", "b.txt", "c.txt", "d.txt"])
            mock_scanner = Mock()
            mock_scanner.scan.return_value = files
            mock_scanner_class.return_value = mock_scanner
            db_session.add(Source(
                id="win_src", name="Win", root_path=str(root),
                include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
            ))
            db_session.commit()
            order = []
            mock_search_service.index_documents.side_effect = None
            uids = iter(range(1, 100))

            async def submit(docs):
                order.append("submit")
                return {"task_uid": next(uids)}

            async def wait(uid, timeout_ms=30000):
                order.append("wait")

            mock_search_service.index_documents.side_effect = submit
            mock_search_service.wait_for_index_task.side_effect = wait

            stats = await IndexingService(db_session, mock_search_service).index_source("win_src")

            assert stats.successful == 4
            assert order[:4] == ["submit"] * 4
            assert order.count("wait") == 4

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_task_that_fails_in_the_middle_only_fails_its_own_file(
        self, mock_scanner_class, db_session, mock_search_service, monkeypatch
    ):
        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = self._files(root, ["a.txt", "b.txt", "c.txt"])
            mock_scanner = Mock()
            mock_scanner.scan.return_value = files
            mock_scanner_class.return_value = mock_scanner
            db_session.add(Source(
                id="mid_src", name="Mid", root_path=str(root),
                include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
            ))
            db_session.commit()
            self._service_with_uids(mock_search_service)
            submitted = []
            inner_submit = mock_search_service.index_documents.side_effect

            def record(docs):
                submitted.append(docs[0].path)
                return inner_submit(docs)

            mock_search_service.index_documents.side_effect = record

            async def wait(uid, timeout_ms=30000):
                if uid == 2:
                    raise IndexTaskFailedError("Meilisearch indexing task failed: disk full")

            mock_search_service.wait_for_index_task.side_effect = wait

            stats = await IndexingService(db_session, mock_search_service).index_source("mid_src")

            # the second submitted batch is the one that fails (files come from a set, so order varies)
            failed_path = submitted[1]
            assert stats.successful == 2
            assert stats.failed == 1
            statuses = {f.path: f.status for f in db_session.query(IndexedFile).filter_by(source_id="mid_src")}
            assert statuses[failed_path] == "failed"
            assert sorted(statuses.values()) == ["failed", "success", "success"]
            failed_error = db_session.query(IndexedFile).filter_by(source_id="mid_src", status="failed").one().error_message
            assert "disk full" in failed_error
            removed = mock_search_service.delete_documents_confirmed.await_args.args[0]
            assert removed == [document_id_for_path("mid_src", failed_path)]


class TestUnknownBatchOutcome:
    """A timeout or dropped connection doesn't say whether the engine applied the batch"""

    @staticmethod
    def _add_source(db, source_id, root):
        db.add(Source(
            id=source_id, name=source_id, root_path=str(root),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db.commit()

    @staticmethod
    def _scanner(mock_scanner_class, files):
        mock_scanner = Mock()
        mock_scanner.scan.return_value = files
        mock_scanner_class.return_value = mock_scanner

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_timed_out_batch_is_not_deleted_and_is_sent_again(
        self, mock_scanner_class, db_session, mock_search_service, monkeypatch
    ):
        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = [str(root / "a.txt"), str(root / "b.txt")]
            for f in files:
                Path(f).write_text(f"text of {f}")
            self._scanner(mock_scanner_class, files)
            self._add_source(db_session, "timeout_src", root)
            first_batch = []

            def record_first(docs):
                first_batch.append(docs[0].path)
                return {"task_uid": len(first_batch)}

            mock_search_service.index_documents.side_effect = record_first

            async def wait(uid, timeout_ms=30000):
                if uid == 1:
                    raise TimeoutError("waited too long")

            mock_search_service.wait_for_index_task.side_effect = wait
            await IndexingService(db_session, mock_search_service).index_source("timeout_src")

            # the batch may still be applied later, so nothing may be deleted for it
            mock_search_service.delete_documents_confirmed.assert_not_awaited()
            timed_out = first_batch[0]
            statuses = {r.path: r.status for r in db_session.query(IndexedFile).filter_by(source_id="timeout_src")}
            assert statuses[timed_out] == "unconfirmed"
            assert sorted(statuses.values()) == ["success", "unconfirmed"]

            # next scan sends the unconfirmed file again, even though its size and mtime match
            mock_search_service.index_documents.side_effect = None
            mock_search_service.index_documents.reset_mock()
            mock_search_service.wait_for_index_task.side_effect = None
            mock_search_service.index_documents.return_value = {"task_uid": 500}
            stats = await IndexingService(db_session, mock_search_service).index_source("timeout_src")

            assert stats.successful == 1
            resent = [c.args[0][0].path for c in mock_search_service.index_documents.await_args_list]
            assert resent == [timed_out]
            statuses = {r.path: r.status for r in db_session.query(IndexedFile).filter_by(source_id="timeout_src")}
            assert set(statuses.values()) == {"success"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reset_error", [
        RuntimeError("Meilisearch delete task did not succeed: failed"),
        TimeoutError("reset did not finish"),
    ], ids=["never-reached-engine", "timed-out"])
    @patch('app.services.indexer.FileScanner')
    async def test_failed_reset_keeps_paths_so_next_scan_removes_deleted_files(
        self, mock_scanner_class, reset_error, db_session, mock_search_service, test_directory
    ):
        kept_file = str(test_directory / "file1.txt")
        gone_file = str(test_directory / "gone.txt")
        self._scanner(mock_scanner_class, [kept_file, str(test_directory / "file2.txt")])
        self._add_source(db_session, "reset_fail", test_directory)
        for path in (kept_file, gone_file):
            db_session.add(IndexedFile(
                source_id="reset_fail", path=path, size_bytes=1,
                modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
                indexed_at=datetime.now(timezone.utc).replace(tzinfo=None), status="success",
            ))
        db_session.commit()
        unconfirmed_when_delete_ran = []

        async def failing_reset(filter_str, timeout_ms=30000):
            # the marked rows must already be committed when the engine reset is sent
            unconfirmed_when_delete_ran.append(
                Session(bind=db_session.get_bind()).query(IndexedFile)
                .filter_by(source_id="reset_fail", status="unconfirmed").count()
            )
            raise reset_error

        mock_search_service.delete_documents_by_filter_confirmed.side_effect = failing_reset

        with pytest.raises(type(reset_error)):
            await IndexingService(db_session, mock_search_service).index_source("reset_fail", full=True)

        assert unconfirmed_when_delete_ran == [2]
        rows = db_session.query(IndexedFile).filter_by(source_id="reset_fail").all()
        assert {r.path: r.status for r in rows} == {kept_file: "unconfirmed", gone_file: "unconfirmed"}

        # the next scan knows gone.txt's path, so it deletes it, and sends the unconfirmed file again
        mock_search_service.delete_documents_by_filter_confirmed.side_effect = None
        mock_search_service.index_documents.reset_mock()
        mock_search_service.delete_documents_confirmed.reset_mock()
        await IndexingService(db_session, mock_search_service).index_source("reset_fail")

        mock_search_service.delete_documents_confirmed.assert_awaited_once_with([document_id_for_path("reset_fail", gone_file)])
        resent = [d.path for c in mock_search_service.index_documents.await_args_list for d in c.args[0]]
        assert kept_file in resent
        assert db_session.query(IndexedFile).filter_by(source_id="reset_fail", path=gone_file).count() == 0
        statuses = {r.path: r.status for r in db_session.query(IndexedFile).filter_by(source_id="reset_fail")}
        assert set(statuses.values()) == {"success"}

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_removed_file_row_is_kept_until_its_delete_is_confirmed(
        self, mock_scanner_class, db_session, mock_search_service, test_directory
    ):
        kept_file = str(test_directory / "file1.txt")
        gone_file = str(test_directory / "gone.txt")
        self._scanner(mock_scanner_class, [kept_file, str(test_directory / "file2.txt")])
        self._add_source(db_session, "del_confirm", test_directory)
        for path in (kept_file, gone_file):
            db_session.add(IndexedFile(
                source_id="del_confirm", path=path, size_bytes=1,
                modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
                indexed_at=datetime.now(timezone.utc).replace(tzinfo=None), status="success",
            ))
        db_session.commit()

        # first scan: the reset fails, so every row is left unconfirmed
        mock_search_service.delete_documents_by_filter_confirmed.side_effect = RuntimeError("reset failed")
        with pytest.raises(RuntimeError):
            await IndexingService(db_session, mock_search_service).index_source("del_confirm", full=True)
        mock_search_service.delete_documents_by_filter_confirmed.side_effect = None

        # second scan: the removed file's delete task fails, so its row has to stay
        mock_search_service.delete_documents_confirmed.side_effect = RuntimeError("Meilisearch delete task failed")
        await IndexingService(db_session, mock_search_service).index_source("del_confirm")
        gone_row = db_session.query(IndexedFile).filter_by(source_id="del_confirm", path=gone_file).one()
        assert gone_row.status == "unconfirmed"
        assert mock_search_service.delete_documents_confirmed.await_count == 1

        # third scan: the delete is sent again and this time it succeeds, so the row goes away
        mock_search_service.delete_documents_confirmed.side_effect = None
        mock_search_service.delete_documents_confirmed.reset_mock()
        await IndexingService(db_session, mock_search_service).index_source("del_confirm")
        mock_search_service.delete_documents_confirmed.assert_awaited_once_with([document_id_for_path("del_confirm", gone_file)])
        assert db_session.query(IndexedFile).filter_by(source_id="del_confirm", path=gone_file).count() == 0
        assert {r.status for r in db_session.query(IndexedFile).filter_by(source_id="del_confirm")} == {"success"}

    @pytest.mark.asyncio
    async def test_retry_that_times_out_is_unconfirmed_and_deletes_nothing(
        self, db_session, mock_search_service, test_directory
    ):
        file_path = str(test_directory / "file1.txt")
        source = self._source_row(db_session, "retry_unknown", test_directory)
        db_session.add(IndexedFile(
            source_id="retry_unknown", path=file_path, size_bytes=1, status="failed",
            modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        db_session.commit()
        mock_search_service.index_documents_confirmed.side_effect = TimeoutError("waited too long")

        result = await IndexingService(db_session, mock_search_service).retry_failed_file(source, file_path)

        assert result == "unconfirmed"
        mock_search_service.delete_document.assert_not_awaited()
        mock_search_service.delete_documents_confirmed.assert_not_awaited()
        row = db_session.query(IndexedFile).filter_by(source_id="retry_unknown").one()
        assert row.status == "unconfirmed"

    @pytest.mark.asyncio
    async def test_retry_rejected_by_engine_is_failed_and_its_old_entry_is_removed(
        self, db_session, mock_search_service, test_directory
    ):
        file_path = str(test_directory / "file1.txt")
        source = self._source_row(db_session, "retry_rejected", test_directory)
        db_session.add(IndexedFile(
            source_id="retry_rejected", path=file_path, size_bytes=1, status="unconfirmed",
            modified_at=datetime.now(timezone.utc).replace(tzinfo=None),
            indexed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        db_session.commit()
        mock_search_service.index_documents_confirmed.side_effect = IndexTaskFailedError("disk full")

        result = await IndexingService(db_session, mock_search_service).retry_failed_file(source, file_path)

        assert result == "failed"
        mock_search_service.delete_document.assert_awaited_once_with(document_id_for_path("retry_rejected", file_path))
        row = db_session.query(IndexedFile).filter_by(source_id="retry_rejected").one()
        assert row.status == "failed"

    @staticmethod
    def _source_row(db, source_id, root):
        source = Source(
            id=source_id, name=source_id, root_path=str(root),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        )
        db.add(source)
        db.commit()
        return source

    @staticmethod
    def _add_source(db, source_id, root):
        db.add(Source(
            id=source_id, name=source_id, root_path=str(root),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db.commit()

    @staticmethod
    def _scanner(mock_scanner_class, files):
        mock_scanner = Mock()
        mock_scanner.scan.return_value = files
        mock_scanner_class.return_value = mock_scanner


class TestMetadataRowsWithoutAutoflush:
    """Manual reindex and rebuild sessions run with autoflush off"""

    @pytest.fixture
    def unflushed_session(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine, autoflush=False)()
        yield session
        session.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [
        IndexTaskFailedError("Meilisearch indexing task failed: disk full"),
        TimeoutError("waited too long"),
    ])
    @patch('app.services.indexer.FileScanner')
    async def test_failed_batch_leaves_one_row_per_file(
        self, mock_scanner_class, error, unflushed_session, mock_search_service, test_directory
    ):
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(test_directory / "file1.txt")]
        mock_scanner_class.return_value = mock_scanner
        unflushed_session.add(Source(
            id="rows_src", name="Rows", root_path=str(test_directory),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        unflushed_session.commit()
        mock_search_service.wait_for_index_task.side_effect = error

        stats = await IndexingService(unflushed_session, mock_search_service).index_source("rows_src")

        assert stats.failed == 1
        rows = unflushed_session.query(IndexedFile).filter_by(source_id="rows_src").all()
        assert len(rows) == 1
        assert rows[0].status in {"failed", "unconfirmed"}


class TestRunHoldsNoWriterLock:
    """Recorded files stay unflushed until the run commits, so other sessions can still write"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_other_session_can_commit_while_task_confirmation_is_pending(
        self, mock_scanner_class, tmp_path, mock_search_service, monkeypatch
    ):
        from sqlalchemy.exc import OperationalError

        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        root = tmp_path / "docs"
        root.mkdir()
        files = [str(root / "a.txt"), str(root / "b.txt")]
        for f in files:
            Path(f).write_text(f"text of {f}")
        mock_scanner = Mock()
        mock_scanner.scan.return_value = files
        mock_scanner_class.return_value = mock_scanner

        engine = create_engine(f"sqlite:///{tmp_path / 'onesearch.db'}", connect_args={"timeout": 0.5})
        Base.metadata.create_all(engine)
        make_session = sessionmaker(bind=engine, autoflush=False)
        worker_db = make_session()
        other_db = make_session()
        try:
            worker_db.add(Source(
                id="lock_src", name="Lock", root_path=str(root),
                include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
            ))
            worker_db.commit()
            other_writes = []

            async def wait_while_other_session_writes(task_uid, timeout_ms=30000):
                # both files are recorded but the run hasn't committed yet
                try:
                    other_db.add(AppSetting(key=f"unrelated-{len(other_writes)}", value="written during scan"))
                    other_db.commit()
                    other_writes.append("ok")
                except OperationalError as e:
                    other_db.rollback()
                    other_writes.append(str(e))

            mock_search_service.wait_for_index_task.side_effect = wait_while_other_session_writes
            await IndexingService(worker_db, mock_search_service).index_source("lock_src")

            assert other_writes and all(w == "ok" for w in other_writes)
            rows = worker_db.query(IndexedFile).filter_by(source_id="lock_src").all()
            assert sorted(r.path for r in rows) == sorted(files)
            assert {r.status for r in rows} == {"success"}
        finally:
            worker_db.close()
            other_db.close()
            engine.dispose()


class TestBatchWindowMemory:
    """Settlement only needs ids and paths, so a settled batch's documents can be freed"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_documents_of_older_batches_are_released_and_only_the_failed_file_is_hit(
        self, mock_scanner_class, db_session, mock_search_service, monkeypatch
    ):
        import gc
        import weakref

        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        monkeypatch.setattr("app.services.indexer.INDEX_WINDOW", 2)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = [f"f{i:02d}.txt" for i in range(25)]
            for name in names:
                (root / name).write_text(f"text of {name}")
            mock_scanner = Mock()
            mock_scanner.scan.return_value = [str(root / n) for n in names]
            mock_scanner_class.return_value = mock_scanner
            db_session.add(Source(
                id="mem_src", name="Mem", root_path=str(root),
                include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
            ))
            db_session.commit()

            refs = []
            paths = []
            released_seen = {}

            # plain functions, not mocks: mocks keep every call argument alive
            async def submit(docs):
                refs.append(weakref.ref(docs[0]))
                paths.append(docs[0].path)
                if len(refs) == 10:
                    gc.collect()
                    released_seen["first"] = refs[0]() is None
                return {"task_uid": len(refs)}

            async def wait(uid, timeout_ms=30000):
                if uid == 3:
                    raise IndexTaskFailedError("Meilisearch indexing task failed: document is too big")

            mock_search_service.index_documents = submit
            mock_search_service.wait_for_index_task.side_effect = wait

            stats = await IndexingService(db_session, mock_search_service).index_source("mem_src")

            assert released_seen == {"first": True}
            assert stats.successful == 24
            assert stats.failed == 1
            # uid 3 is the third batch submitted, whichever file that was (files come from a set)
            failed_path = paths[2]
            failed = db_session.query(IndexedFile).filter_by(source_id="mem_src", status="failed").all()
            assert [r.path for r in failed] == [failed_path]
            removed = mock_search_service.delete_documents_confirmed.await_args.args[0]
            assert removed == [document_id_for_path("mem_src", failed_path)]


class Interrupted(BaseException):
    """Stands in for the process stopping: not an Exception, so the run's error handling won't catch it"""


class TestInterruptedBatch:
    """A stop between submit and settlement must not leave a removed file's document behind"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_next_scan_deletes_doc_for_file_removed_after_interrupted_submit(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path
    ):
        keep = tmp_path / "keep.txt"
        gone = tmp_path / "gone.txt"
        keep.write_text("keep me")
        gone.write_text("about to vanish")
        db_session.add(Source(
            id="interrupt_src", name="Interrupt", root_path=str(tmp_path),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()

        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(keep), str(gone)]
        mock_scanner_class.return_value = mock_scanner

        # the engine accepted the batch, then the process stops before the task is confirmed
        async def stop_before_settlement(task_uid, timeout_ms=30000):
            raise Interrupted()

        mock_search_service.wait_for_index_task.side_effect = stop_before_settlement
        with pytest.raises(Interrupted):
            await IndexingService(db_session, mock_search_service).index_source("interrupt_src")
        # whatever the dead process hadn't committed is gone
        db_session.rollback()

        gone.unlink()
        mock_scanner.scan.return_value = [str(keep)]
        mock_search_service.wait_for_index_task.side_effect = None
        mock_search_service.delete_documents_confirmed.reset_mock()

        await IndexingService(db_session, mock_search_service).index_source("interrupt_src")

        deleted_ids = [
            doc_id
            for call in mock_search_service.delete_documents_confirmed.await_args_list
            for doc_id in call.args[0]
        ]
        assert document_id_for_path("interrupt_src", str(gone)) in deleted_ids
        remaining = db_session.query(IndexedFile).filter_by(source_id="interrupt_src").all()
        assert [r.path for r in remaining] == [str(keep)]


class TestNeedsFullReindexFlag:
    """A source whose rebuild failed gets a full scan next time, even though nothing changed on disk"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_flagged_incremental_scan_runs_full_and_clears_flag_after_success(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path
    ):
        from app.services.full_reindex_flags import mark_needs_full_reindex, needs_full_reindex

        doc = tmp_path / "doc.txt"
        doc.write_text("unchanged since last time")
        db_session.add(Source(
            id="flag_src", name="Flag", root_path=str(tmp_path),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(doc)]
        mock_scanner_class.return_value = mock_scanner
        await IndexingService(db_session, mock_search_service).index_source("flag_src")
        mock_search_service.delete_documents_by_filter_confirmed.reset_mock()
        mock_search_service.index_documents.reset_mock()

        mark_needs_full_reindex(db_session, "flag_src")
        assert needs_full_reindex(db_session, "flag_src")
        await IndexingService(db_session, mock_search_service).index_source("flag_src")

        mock_search_service.delete_documents_by_filter_confirmed.assert_awaited_once()
        resent = [c.args[0][0].path for c in mock_search_service.index_documents.await_args_list]
        assert resent == [str(doc)]
        assert not needs_full_reindex(db_session, "flag_src")

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_flag_stays_when_flagged_scan_cannot_start(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path
    ):
        from app.services.full_reindex_flags import mark_needs_full_reindex, needs_full_reindex

        missing_root = tmp_path / "nas"
        db_session.add(Source(
            id="flag_gone", name="Gone", root_path=str(missing_root),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()
        mark_needs_full_reindex(db_session, "flag_gone")

        with pytest.raises(FileNotFoundError):
            await IndexingService(db_session, mock_search_service).index_source("flag_gone")

        mock_search_service.delete_documents_by_filter_confirmed.assert_not_awaited()
        assert needs_full_reindex(db_session, "flag_gone")


class TestStatusWhileIndexing:
    """Batches in flight are unconfirmed on purpose, so the Status page shouldn't call them failed mid-scan"""

    @staticmethod
    def _seed(db, root):
        db.add(Source(
            id="status_src", name="Status", root_path=str(root),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db.add(IndexedFile(source_id="status_src", path=str(root / "in_flight.txt"), status="unconfirmed"))
        db.add(IndexedFile(source_id="status_src", path=str(root / "broken.txt"), status="failed", error_message="boom"))
        db.commit()

    def test_unconfirmed_rows_are_not_failed_while_the_source_is_indexing(self, db_session, tmp_path):
        from app.services.indexer import IndexingService as Service
        from app.services.scheduler import get_source_lock, put_source_lock

        self._seed(db_session, tmp_path)
        lock = get_source_lock("status_src")
        lock.acquire()
        try:
            status = Service(db_session, Mock()).get_source_status("status_src")
        finally:
            lock.release()
            put_source_lock("status_src")

        assert status["failed"] == 1
        assert [f["path"] for f in status["failed_files"]] == [str(tmp_path / "broken.txt")]

    def test_unconfirmed_rows_count_as_failed_once_nothing_is_indexing(self, db_session, tmp_path):
        from app.services.indexer import IndexingService as Service

        self._seed(db_session, tmp_path)
        status = Service(db_session, Mock()).get_source_status("status_src")

        assert status["failed"] == 2
        assert sorted(f["path"] for f in status["failed_files"]) == sorted(
            [str(tmp_path / "in_flight.txt"), str(tmp_path / "broken.txt")]
        )


class TestSessionKeepsRowsAfterBatchCommits:
    """Committing per batch must not make every loaded row reload on its next read"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_unchanged_rows_are_not_reloaded_after_batch_commits(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path, monkeypatch
    ):
        from sqlalchemy import event

        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        unchanged = [tmp_path / f"same{i}.txt" for i in range(20)]
        changed = tmp_path / "changed.txt"
        for f in unchanged + [changed]:
            f.write_text(f"text {f.name}")
        db_session.add(Source(
            id="expiry_src", name="Expiry", root_path=str(tmp_path),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(f) for f in unchanged + [changed]]
        mock_scanner_class.return_value = mock_scanner
        await IndexingService(db_session, mock_search_service).index_source("expiry_src")

        # touch only one file so the rest are read back as unchanged after commits happen
        changed.write_text("different text, different size")
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db_session.get_bind(), "before_cursor_execute", record)
        try:
            await IndexingService(db_session, mock_search_service).index_source("expiry_src")
        finally:
            event.remove(db_session.get_bind(), "before_cursor_execute", record)

        reloads = [s for s in statements if s.startswith("SELECT") and "indexed_files.id = ?" in s]
        assert reloads == []


class TestEditDuringConfirmation:
    """The stored size and mtime are the ones the submitted text came from, not the ones on disk at settle time"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_file_edited_while_its_batch_is_pending_is_reindexed_next_scan(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path
    ):
        doc = tmp_path / "doc.txt"
        doc.write_text("old text")
        db_session.add(Source(
            id="edit_src", name="Edit", root_path=str(tmp_path),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(doc)]
        mock_scanner_class.return_value = mock_scanner

        async def edit_then_confirm(task_uid, timeout_ms=30000):
            doc.write_text("replacement text that is longer than before")

        mock_search_service.wait_for_index_task.side_effect = edit_then_confirm
        await IndexingService(db_session, mock_search_service).index_source("edit_src")

        mock_search_service.wait_for_index_task.side_effect = None
        mock_search_service.index_documents.reset_mock()
        await IndexingService(db_session, mock_search_service).index_source("edit_src")

        resent = [c.args[0][0].path for c in mock_search_service.index_documents.await_args_list]
        assert resent == [str(doc)]


class TestFullRunKeepsFlagOnRejectedBatch:
    """A full run that couldn't index a file in the engine has not finished its job"""

    @pytest.mark.asyncio
    async def test_incremental_scan_retries_only_rejected_files_after_unflagged_full_run(
        self, db_session, mock_search_service, test_source, tmp_path, monkeypatch
    ):
        from app.config import settings

        monkeypatch.setattr(settings, "meilisearch_batch_size", 2)
        test_source.root_path = str(tmp_path)
        test_source.include_patterns = json.dumps(["**/*"])
        db_session.add(AppSetting(key="unsupported_file_policy", value="skip"))
        db_session.commit()
        for name in ("a.txt", "b.txt", "c.txt", "ignore.rawish"):
            (tmp_path / name).write_text(name)

        service = IndexingService(db_session, mock_search_service)
        mock_search_service.wait_for_index_task.side_effect = [
            IndexTaskFailedError("disk full"),
            None,
        ]
        stats = await service.index_source(test_source.id, full=True)
        assert (stats.failed, stats.successful, stats.skipped) == (2, 1, 1)
        # Processing order varies. The first batch is the one the engine rejected.
        first_batch = mock_search_service.index_documents.await_args_list[0].args[0]
        rejected = {doc.path for doc in first_batch}

        mock_search_service.wait_for_index_task.side_effect = None
        mock_search_service.index_documents.reset_mock()
        mock_search_service.delete_documents_by_filter_confirmed.reset_mock()
        stats = await service.index_source(test_source.id)

        mock_search_service.delete_documents_by_filter_confirmed.assert_not_awaited()
        mock_search_service.index_documents.assert_awaited_once()
        resent = mock_search_service.index_documents.await_args.args[0]
        assert {doc.path for doc in resent} == rejected
        assert (stats.successful, stats.unchanged_files) == (2, 2)
        rows = db_session.query(IndexedFile).filter_by(source_id=test_source.id).all()
        assert sorted(row.status for row in rows) == ["skipped", "success", "success", "success"]

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_flagged_run_with_rejected_batch_keeps_flag_and_next_scan_is_full(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path
    ):
        from app.services.full_reindex_flags import mark_needs_full_reindex, needs_full_reindex

        doc = tmp_path / "doc.txt"
        doc.write_text("only file")
        db_session.add(Source(
            id="rej_src", name="Rejected", root_path=str(tmp_path),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(doc)]
        mock_scanner_class.return_value = mock_scanner
        mark_needs_full_reindex(db_session, "rej_src")

        mock_search_service.wait_for_index_task.side_effect = IndexTaskFailedError(
            "Meilisearch indexing task failed: document is too big"
        )
        stats = await IndexingService(db_session, mock_search_service).index_source("rej_src")

        assert stats.failed == 1
        assert stats.needs_full_reindex
        assert needs_full_reindex(db_session, "rej_src")

        mock_search_service.wait_for_index_task.side_effect = None
        mock_search_service.delete_documents_by_filter_confirmed.reset_mock()
        mock_search_service.index_documents.reset_mock()
        stats = await IndexingService(db_session, mock_search_service).index_source("rej_src")

        mock_search_service.delete_documents_by_filter_confirmed.assert_awaited_once()
        resent = [c.args[0][0].path for c in mock_search_service.index_documents.await_args_list]
        assert resent == [str(doc)]
        assert not stats.needs_full_reindex
        assert not needs_full_reindex(db_session, "rej_src")


class TestBusyErrorBeforeSubmit:
    """A busy error on the pre-submit commit has to reach the run's rollback, not the per-file catch"""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_busy_commit_before_submit_raises_original_error_and_records_no_failure(
        self, mock_scanner_class, db_session, mock_search_service, tmp_path, monkeypatch
    ):
        from app.config import settings

        # a one-file batch is submitted inside the file loop, where the per-file catch sits
        monkeypatch.setattr(settings, "meilisearch_batch_size", 1)
        import sqlite3

        from sqlalchemy import event
        from sqlalchemy.exc import OperationalError

        doc = tmp_path / "doc.txt"
        doc.write_text("busy")
        db_session.add(Source(
            id="busy_src", name="Busy", root_path=str(tmp_path),
            include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
        ))
        db_session.commit()
        mock_scanner = Mock()
        mock_scanner.scan.return_value = [str(doc)]
        mock_scanner_class.return_value = mock_scanner

        # the first INSERT into indexed_files is the flush of the pre-submit commit
        state = {"hit": False}

        def busy_first_insert(conn, cursor, statement, parameters, context, executemany):
            if not state["hit"] and statement.startswith("INSERT INTO indexed_files"):
                state["hit"] = True
                raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

        engine = db_session.get_bind()
        event.listen(engine, "before_cursor_execute", busy_first_insert)
        try:
            with pytest.raises(OperationalError, match="database is locked"):
                await IndexingService(db_session, mock_search_service).index_source("busy_src")
        finally:
            event.remove(engine, "before_cursor_execute", busy_first_insert)

        mock_search_service.index_documents.assert_not_awaited()
        db_session.rollback()
        assert db_session.query(IndexedFile).filter_by(source_id="busy_src", status="failed").count() == 0


class TestRowLookupsStayInMemory:
    """A run reads indexed_files once. Looking rows up per file is what made big runs quadratic."""

    @pytest.mark.asyncio
    @patch('app.services.indexer.FileScanner')
    async def test_a_run_does_not_query_indexed_files_per_file(
        self, mock_scanner_class, db_session, mock_search_service, monkeypatch
    ):
        from sqlalchemy import event

        from app.config import settings
        monkeypatch.setattr(settings, "meilisearch_batch_size", 5)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = [f"f{i:02d}.txt" for i in range(30)]
            for name in names:
                (root / name).write_text(f"text of {name}")
            mock_scanner = Mock()
            mock_scanner.scan.return_value = [str(root / n) for n in names]
            mock_scanner_class.return_value = mock_scanner
            db_session.add(Source(
                id="lookup_src", name="Lookup", root_path=str(root),
                include_patterns=json.dumps(["**/*.txt"]), exclude_patterns=json.dumps([]),
            ))
            db_session.commit()

            reads = []

            def count_reads(conn, cursor, statement, *args):
                if statement.lstrip().upper().startswith("SELECT") and "FROM indexed_files" in statement:
                    reads.append(statement)

            event.listen(db_session.bind, "before_cursor_execute", count_reads)
            try:
                stats = await IndexingService(db_session, mock_search_service).index_source("lookup_src")
            finally:
                event.remove(db_session.bind, "before_cursor_execute", count_reads)

            assert stats.successful == 30
            # one read loads the rows the run starts with, everything after comes from memory
            assert len(reads) <= 1
