import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator, Iterable

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.storage_deletion import StorageDeletion
from app.models.version import ResumeVersion
from app.services.storage_service import StorageService

logger = logging.getLogger(__name__)


async def is_referenced(session: AsyncSession, path: str) -> bool:
    result = await session.execute(
        select(ResumeVersion.id).where(
            or_(ResumeVersion.base_template_url == path, ResumeVersion.final_pdf_url == path)
        ).limit(1)
    )
    return result.scalar_one_or_none() is not None


async def drain_pending_deletions(
    session: AsyncSession, paths: Iterable[str] | None = None, *, limit: int = 100
) -> tuple[int, int]:
    stmt = select(StorageDeletion.path).order_by(StorageDeletion.created_at, StorageDeletion.path).limit(limit)
    if paths is not None:
        stmt = stmt.where(StorageDeletion.path.in_(list(paths)))
    pending = list((await session.scalars(stmt)).all())
    removed = failed = 0
    for path in pending:
        try:
            if await is_referenced(session, path):
                logger.warning("Storage cleanup skipped: object still referenced")
                failed += 1
                continue
            await StorageService.delete_file(path)
            await session.execute(delete(StorageDeletion).where(StorageDeletion.path == path))
            await session.commit()
            removed += 1
        except Exception:
            await session.rollback()
            failed += 1
            logger.exception("Storage cleanup failed; queued for retry")
    return removed, failed


class StorageTransaction:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.created: list[str] = []
        self.obsolete: set[str] = set()

    async def save(self, raw_bytes: bytes) -> str:
        file_id = StorageService.new_file_id()
        path = StorageService.path_for(file_id)
        self.created.append(path)
        try:
            return await StorageService.save_file(file_id, raw_bytes)
        except FileExistsError:
            self.created.remove(path)
            raise

    def delete_after_commit(self, paths: Iterable[str]) -> None:
        for path in set(paths) - self.obsolete:
            self.session.add(StorageDeletion(path=path))
            self.obsolete.add(path)

    async def rollback_new_files(self) -> None:
        for path in self.created:
            try:
                await StorageService.delete_file(path)
            except Exception:
                logger.exception("New object cleanup failed; offline reconciliation required")


@asynccontextmanager
async def storage_transaction(session: AsyncSession) -> AsyncIterator[StorageTransaction]:
    tx = StorageTransaction(session)
    try:
        yield tx
        await session.flush()
    except BaseException as exc:
        await session.rollback()
        # Cancellation can leave an S3 upload running in its worker thread.
        if isinstance(exc, Exception):
            await tx.rollback_new_files()
        raise

    try:
        await session.commit()
    except BaseException:
        # A lost connection during COMMIT may mean it actually succeeded.
        # Keep new objects until their references can be checked offline.
        await session.rollback()
        logger.exception("Storage transaction commit failed; reconcile before deleting new objects")
        raise

    if tx.obsolete:
        try:
            async with AsyncSession(bind=session.bind, expire_on_commit=False) as cleanup_session:
                await drain_pending_deletions(cleanup_session, tx.obsolete)
        except Exception:
            logger.exception("Post-commit storage cleanup deferred")
