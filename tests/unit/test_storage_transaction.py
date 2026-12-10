from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.config import settings
from app.models.storage_deletion import StorageDeletion
from app.services import storage_transaction as transactions
from app.services.storage_service import StorageService
from app.services.storage_transaction import drain_pending_deletions, storage_transaction


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))
    return tmp_path


def session_stub():
    return SimpleNamespace(
        flush=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock(), add=Mock(),
        bind=None, scalars=AsyncMock(), execute=AsyncMock(),
    )


async def test_failure_before_commit_preserves_old_and_removes_new(storage):
    old = await StorageService.save_file("old", b"old")
    session = session_stub()
    with pytest.raises(RuntimeError):
        async with storage_transaction(session) as tx:
            new = await tx.save(b"new")
            tx.delete_after_commit([old])
            raise RuntimeError("insert failed")
    assert await StorageService.get_file(old) == b"old"
    assert not (storage / new.split("/")[-1]).exists()
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_flush_failure_compensates_new_upload(storage):
    session = session_stub()
    session.flush.side_effect = RuntimeError("flush failed")
    with pytest.raises(RuntimeError):
        async with storage_transaction(session) as tx:
            await tx.save(b"pdf")
    assert list(storage.glob("*.enc")) == []


async def test_uncertain_commit_never_deletes_either_object(storage):
    old = await StorageService.save_file("old", b"old")
    session = session_stub()
    session.commit.side_effect = RuntimeError("connection lost")
    with pytest.raises(RuntimeError):
        async with storage_transaction(session) as tx:
            new = await tx.save(b"new")
            tx.delete_after_commit([old])
    assert await StorageService.get_file(old) == b"old"
    assert await StorageService.get_file(new) == b"new"
    session.rollback.assert_awaited_once()


async def test_cleanup_occurs_only_after_commit(storage, monkeypatch):
    old = await StorageService.save_file("old", b"old")
    session = session_stub()
    cleanup = AsyncMock()
    cleanup.__aenter__.return_value = session_stub()
    monkeypatch.setattr(transactions, "AsyncSession", Mock(return_value=cleanup))

    async def drain(_, paths):
        session.commit.assert_awaited_once()
        assert paths == {old}
        await StorageService.delete_file(old)
        return 1, 0

    monkeypatch.setattr(transactions, "drain_pending_deletions", drain)
    async with storage_transaction(session) as tx:
        new = await tx.save(b"new")
        tx.delete_after_commit([old, old])
        assert await StorageService.get_file(old) == b"old"
    assert len(list(storage.glob("*.enc"))) == 1
    assert await StorageService.get_file(new) == b"new"
    session.add.assert_called_once()
    assert isinstance(session.add.call_args.args[0], StorageDeletion)
    assert session.add.call_args.args[0].path == old


async def test_queue_cleanup_failure_keeps_record_for_retry(storage, monkeypatch):
    path = await StorageService.save_file("old", b"old")
    session = session_stub()
    session.scalars.return_value = Mock(all=Mock(return_value=[path]))
    session.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=None))
    original_delete = StorageService.delete_file
    monkeypatch.setattr(StorageService, "delete_file", AsyncMock(side_effect=OSError("unavailable")))
    assert await drain_pending_deletions(session) == (0, 1)
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()
    assert await StorageService.get_file(path) == b"old"
    monkeypatch.setattr(StorageService, "delete_file", original_delete)
    assert await drain_pending_deletions(session) == (1, 0)
    session.commit.assert_awaited_once()
    assert list(storage.glob("*.enc")) == []


async def test_cleanup_never_deletes_referenced_object(storage):
    path = await StorageService.save_file("old", b"old")
    session = session_stub()
    session.scalars.return_value = Mock(all=Mock(return_value=[path]))
    session.execute.return_value = Mock(scalar_one_or_none=Mock(return_value=42))
    assert await drain_pending_deletions(session) == (0, 1)
    session.commit.assert_not_awaited()
    assert await StorageService.get_file(path) == b"old"


async def test_failed_storage_write_compensates_partial_file(storage, monkeypatch):
    original_save = StorageService.save_file

    async def fail(file_id, data):
        await original_save(file_id, data)
        raise OSError("storage response lost")

    monkeypatch.setattr(StorageService, "save_file", fail)
    with pytest.raises(OSError):
        async with storage_transaction(session_stub()) as tx:
            await tx.save(b"pdf")
    assert list(storage.glob("*.enc")) == []


async def test_local_collision_does_not_delete_existing_file(storage, monkeypatch):
    path = await StorageService.save_file("old", b"old")
    monkeypatch.setattr(StorageService, "new_file_id", lambda: "old")
    with pytest.raises(FileExistsError):
        async with storage_transaction(session_stub()) as tx:
            await tx.save(b"new")
    assert await StorageService.get_file(path) == b"old"


async def test_queue_sql_and_retry_with_real_sqlite(storage, monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.db.base import BaseModel
    from app.models.section import ResumeSection
    from app.models.user import User
    from app.models.version import ResumeVersion

    engine = create_engine("sqlite://")
    BaseModel.metadata.create_all(engine)
    referenced = await StorageService.save_file("referenced", b"keep")
    obsolete = await StorageService.save_file("obsolete", b"remove")
    with Session(engine) as sync:
        user = User(email="test@example.com", hashed_password="unused")
        sync.add(user)
        sync.flush()
        section = ResumeSection(user_id=user.id, domain_name="test", shareable_slug="test-slug")
        sync.add(section)
        sync.flush()
        sync.add(ResumeVersion(section_id=section.id, version_number=1, base_template_url=referenced,
                               coordinate_map={}, content={}, page_info=[]))
        sync.add_all([StorageDeletion(path=referenced), StorageDeletion(path=obsolete)])
        sync.commit()

        adapter = SimpleNamespace(
            scalars=AsyncMock(side_effect=sync.scalars), execute=AsyncMock(side_effect=sync.execute),
            commit=AsyncMock(side_effect=sync.commit), rollback=AsyncMock(side_effect=sync.rollback),
        )
        assert await drain_pending_deletions(adapter) == (1, 1)
        assert list(sync.scalars(select(StorageDeletion.path))) == [referenced]
        assert await StorageService.get_file(referenced) == b"keep"
        assert not (storage / "obsolete.enc").exists()
    engine.dispose()
