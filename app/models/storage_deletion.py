from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import BaseModel


class StorageDeletion(BaseModel):
    __tablename__ = "storage_deletions"

    path: Mapped[str] = mapped_column(String(500), primary_key=True)
