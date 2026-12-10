from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
import pytest

from app.models.storage_deletion import StorageDeletion
from app.repositories.version_repo import VersionRepository
from app.services.storage_service import StorageService
from app.services.storage_transaction import drain_pending_deletions


async def test_failed_upload_cleans_new_object(client, headers, section, make_pdf, isolated_storage_dir, monkeypatch):
    async def fail(*args, **kwargs):
        raise IntegrityError("insert", {}, RuntimeError("duplicate"))

    monkeypatch.setattr(VersionRepository, "create", fail)
    response = await client.post(
        f"/api/v1/sections/{section['id']}/versions", headers=headers,
        files={"file": ("resume.pdf", make_pdf(), "application/pdf")},
    )
    assert response.status_code == 409
    assert list(isolated_storage_dir.glob("*.enc")) == []


async def test_edit_flush_failure_keeps_previous_pdf(client, headers, section, upload, isolated_storage_dir, monkeypatch):
    version = await upload(section["id"])
    sid = next(iter(version["content"]))
    url = f"/api/v1/versions/{version['id']}"
    assert (await client.patch(url, json={"updated_content": {sid: "First"}}, headers=headers)).status_code == 200
    before = (await client.get(f"{url}/download", headers=headers)).content
    paths = set(isolated_storage_dir.glob("*.enc"))

    original = AsyncSession.flush

    async def fail(self, *args, **kwargs):
        if any(isinstance(obj, StorageDeletion) for obj in self.new):
            raise RuntimeError("injected flush failure")
        return await original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "flush", fail)
        with pytest.raises(RuntimeError, match="injected flush failure"):
            await client.patch(url, json={"updated_content": {sid: "Second"}}, headers=headers)
    assert set(isolated_storage_dir.glob("*.enc")) == paths
    assert (await client.get(f"{url}/download", headers=headers)).content == before


async def test_failed_cleanup_remains_durable(client, headers, section, upload, isolated_storage_dir, db_session, monkeypatch):
    version = await upload(section["id"])

    async def fail(path):
        raise OSError("storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(StorageService, "delete_file", fail)
        response = await client.delete(f"/api/v1/versions/{version['id']}", headers=headers)
    assert response.status_code == 204
    assert len(list(isolated_storage_dir.glob("*.enc"))) == 1
    assert len((await db_session.scalars(select(StorageDeletion))).all()) == 1
    assert await drain_pending_deletions(db_session) == (1, 0)
    assert list(isolated_storage_dir.glob("*.enc")) == []
    assert (await db_session.scalars(select(StorageDeletion))).all() == []


async def test_commit_response_lost_does_not_delete_committed_pdf(client, headers, section, upload, isolated_storage_dir, monkeypatch):
    version = await upload(section["id"])
    sid = next(iter(version["content"]))
    url = f"/api/v1/versions/{version['id']}"
    assert (await client.patch(url, json={"updated_content": {sid: "First"}}, headers=headers)).status_code == 200
    original = AsyncSession.commit
    raised = False

    async def lose_response(self):
        nonlocal raised
        await original(self)
        if not raised:
            raised = True
            raise RuntimeError("commit response lost")

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", lose_response)
        with pytest.raises(RuntimeError, match="commit response lost"):
            await client.patch(url, json={"updated_content": {sid: "Second"}}, headers=headers)
    assert len(list(isolated_storage_dir.glob("*.enc"))) == 3
    current = await client.get(url, headers=headers)
    assert current.json()["content"][sid] == "Second"
    assert (await client.get(f"{url}/download", headers=headers)).status_code == 200
