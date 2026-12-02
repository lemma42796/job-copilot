"""保留旧笔记片段，供历史记录和岗位资料匹配使用。"""

from __future__ import annotations

from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, DateTime, Integer, String, Text, func
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column

from jobcopilot_api.models.base import Base, IDMixin


class NoteChunk(Base, IDMixin):
    __tablename__ = "note_chunks"

    # P0 数据隔离:所有业务表按 user_id 归属,service 层每条查询都必须带上它。
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    note_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    folder_path: Mapped[list[str]] = mapped_column(
        postgresql.ARRAY(Text()), nullable=False
    )
    heading_path: Mapped[list[str]] = mapped_column(
        postgresql.ARRAY(Text()), nullable=False
    )
    heading_level: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)

    content: Mapped[str] = mapped_column(Text(), nullable=False)


    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024))
    embed_model: Mapped[str | None] = mapped_column(String(50))
    embed_version: Mapped[str | None] = mapped_column(String(20))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
