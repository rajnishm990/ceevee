import argparse
import asyncio
import re
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.models.version import ResumeVersion
from app.services.storage_service import S3_PREFIX, StorageService, s3
from app.services.storage_transaction import drain_pending_deletions

OBJECT_NAME = re.compile(r"[0-9a-f]{32}\.enc\Z")


def storage_objects() -> list[str]:
    if settings.STORAGE_BACKEND == "local":
        return [
            str(path) for path in Path(settings.LOCAL_STORAGE_DIR).glob("*.enc")
            if path.is_file() and not path.is_symlink() and OBJECT_NAME.fullmatch(path.name)
        ]

    keys = []
    for page in s3().get_paginator("list_objects_v2").paginate(
        Bucket=settings.S3_BUCKET_NAME, Prefix=S3_PREFIX
    ):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.startswith(S3_PREFIX) and OBJECT_NAME.fullmatch(key[len(S3_PREFIX):]):
                keys.append(key)
    return keys


def canonical_path(path: str) -> str:
    if settings.STORAGE_BACKEND == "local":
        return str(Path(path).resolve())
    return path


async def find_orphans() -> list[str]:
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(ResumeVersion.base_template_url, ResumeVersion.final_pdf_url)
        )).all()
    referenced = {canonical_path(path) for row in rows for path in row if path}
    objects = await asyncio.to_thread(storage_objects)
    return sorted(path for path in objects if canonical_path(path) not in referenced)


async def run(args) -> int:
    try:
        if args.retry:
            async with AsyncSessionLocal() as session:
                removed, failed = await drain_pending_deletions(session, limit=args.limit)
            print(f"Deleted: {removed}; deferred: {failed} (up to {args.limit} examined)")
            return int(failed > 0)

        orphans = await find_orphans()
        print(f"Unreferenced objects: {len(orphans)}")
        for path in orphans:
            print(path)
        if args.apply:
            for path in orphans:
                await StorageService.delete_file(path)
            print(f"Deleted: {len(orphans)}")
        else:
            print("Dry run: no objects deleted.")
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Retry storage cleanup or reconcile orphaned objects.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--retry", action="store_true", help="Retry committed deletion records")
    mode.add_argument("--orphans", action="store_true", help="List unreferenced objects in the configured storage")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--offline", action="store_true", help="Confirm all writers are stopped and storage is dedicated to this database")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    if args.retry and (args.apply or args.offline):
        parser.error("--apply and --offline are only for orphan reconciliation")
    if args.apply and not args.offline:
        parser.error("Stop all application writers, verify backups and configuration, then pass --offline")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
