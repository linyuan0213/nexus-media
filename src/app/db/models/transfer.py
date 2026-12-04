"""
转移相关模型
包含: 转移账本、转移事件、未知转移记录
"""

from typing import Any

from sqlalchemy import Index, Integer, Sequence, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base


class TRANSFERLEDGER(Base):
    """统一转移/同步账本，P1 双写事实源."""

    __tablename__ = "TRANSFER_LEDGER"
    __table_args__ = (
        Index("uq_TRANSFER_LEDGER_LEDGER_KEY", "LEDGER_KEY", unique=True),
        Index("INDX_TRANSFER_LEDGER_SOURCE", "SOURCE_KEY"),
        Index("INDX_TRANSFER_LEDGER_DEST", "DEST_KEY"),
        Index("INDX_TRANSFER_LEDGER_IDENTITY", "IDENTITY_ID", "SEASON_NUMBER", "EPISODE_NUMBER"),
    )

    ID: Mapped[int] = mapped_column(Integer, Sequence("ID"), primary_key=True)
    LEDGER_KEY: Mapped[str] = mapped_column(String(64), nullable=False)
    SOURCE_KEY: Mapped[str] = mapped_column(String(64), nullable=False)
    DEST_KEY: Mapped[str] = mapped_column(String(64), nullable=False)
    SOURCE_PATH: Mapped[str] = mapped_column(String(1024))
    SOURCE_FILENAME: Mapped[str] = mapped_column(String(512))
    SOURCE_BACKEND: Mapped[str] = mapped_column(String(64), default="local")
    DEST_PATH: Mapped[str] = mapped_column(String(1024))
    DEST_FILENAME: Mapped[str] = mapped_column(String(512))
    DEST_BACKEND: Mapped[str] = mapped_column(String(64), default="local")
    ORIGIN: Mapped[str] = mapped_column(String(32), default="transfer")
    MODE: Mapped[str] = mapped_column(String(32), default="")
    ROLE: Mapped[str] = mapped_column(String(16), default="primary")
    KIND: Mapped[str] = mapped_column(String(8), default="file")
    SOURCE: Mapped[str] = mapped_column(String(255), default="")
    CATEGORY: Mapped[str] = mapped_column(String(255), default="")
    POSTER: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    MEDIA_TYPE: Mapped[str] = mapped_column(String(32), default="")
    TITLE: Mapped[str] = mapped_column(String(255), default="")
    YEAR: Mapped[str] = mapped_column(String(16), default="")
    TMDBID: Mapped[int] = mapped_column(Integer, default=0)
    IDENTITY_ID: Mapped[str | None] = mapped_column(String(26), nullable=True)
    SERIES_KEY: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ANCHOR_PROVIDER: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ANCHOR_EXTERNAL_ID: Mapped[str | None] = mapped_column(String(255), nullable=True)
    CONTENT_PROFILE: Mapped[str | None] = mapped_column(String(64), nullable=True)
    SEASON_NUMBER: Mapped[int | None] = mapped_column(Integer, nullable=True)
    EPISODE_NUMBER: Mapped[int | None] = mapped_column(Integer, nullable=True)
    EPISODE_END: Mapped[int | None] = mapped_column(Integer, nullable=True)
    SOURCE_STATE: Mapped[str | None] = mapped_column(String(16), nullable=True)
    SOURCE_DELETED_AT: Mapped[str | None] = mapped_column(String(20), nullable=True)
    DEST_STATE: Mapped[str | None] = mapped_column(String(16), nullable=True)
    DEST_DELETED_AT: Mapped[str | None] = mapped_column(String(20), nullable=True)
    USER_DELETED_DEST_AT: Mapped[str | None] = mapped_column(String(20), nullable=True)
    OWNER_USER_ID: Mapped[int | None] = mapped_column(Integer, nullable=True)
    REPAIR_COUNT: Mapped[int] = mapped_column(Integer, default=0)
    LAST_EVENT_ID: Mapped[int | None] = mapped_column(Integer, nullable=True)
    PURGED_AT: Mapped[str | None] = mapped_column(String(20), nullable=True)
    FIRST_AT: Mapped[str] = mapped_column(String(20), default="")
    LAST_AT: Mapped[str] = mapped_column(String(20), default="")
    FILES_CHECKED_AT: Mapped[str | None] = mapped_column(String(20), nullable=True)
    PLACEMENT_COUNT: Mapped[int] = mapped_column(Integer, default=0)

    def as_dict(self) -> dict[str, Any]:
        return {c.name: getattr(self, c.name) for c in self.__table__.columns}


class TRANSFEREVENT(Base):
    """append-only 转移/同步事件时间线."""

    __tablename__ = "TRANSFER_EVENT"
    __table_args__ = (
        Index("uq_TRANSFER_EVENT_KEY", "EVENT_KEY", unique=True),
        Index("INDX_TRANSFER_EVENT_LEDGER", "LEDGER_ID", "OCCURRED_AT", "ID"),
        Index("INDX_TRANSFER_EVENT_IDENTITY", "IDENTITY_ID", "SEASON_NUMBER", "EPISODE_NUMBER", "OCCURRED_AT"),
        Index("INDX_TRANSFER_EVENT_TYPE", "EVENT_TYPE", "OCCURRED_AT"),
        Index("INDX_TRANSFER_EVENT_TRACE", "TRACE_ID"),
    )

    ID: Mapped[int] = mapped_column(Integer, Sequence("ID"), primary_key=True)
    EVENT_KEY: Mapped[str] = mapped_column(String(128), nullable=False)
    LEDGER_ID: Mapped[int | None] = mapped_column(Integer, nullable=True)
    LEDGER_KEY: Mapped[str] = mapped_column(String(64), default="")
    EVENT_TYPE: Mapped[str] = mapped_column(String(64), nullable=False)
    STATUS: Mapped[str] = mapped_column(String(16), default="succeeded")
    ORIGIN: Mapped[str] = mapped_column(String(32), default="")
    MODE: Mapped[str] = mapped_column(String(32), default="")
    ROLE: Mapped[str] = mapped_column(String(16), default="primary")
    KIND: Mapped[str] = mapped_column(String(8), default="file")
    SOURCE_KEY: Mapped[str] = mapped_column(String(64), default="")
    SOURCE_BACKEND: Mapped[str] = mapped_column(String(64), default="local")
    SOURCE_PATH: Mapped[str] = mapped_column(String(1024), default="")
    SOURCE_FILENAME: Mapped[str] = mapped_column(String(512), default="")
    DEST_KEY: Mapped[str] = mapped_column(String(64), default="")
    DEST_BACKEND: Mapped[str] = mapped_column(String(64), default="local")
    DEST_PATH: Mapped[str] = mapped_column(String(1024), default="")
    DEST_FILENAME: Mapped[str] = mapped_column(String(512), default="")
    IDENTITY_ID: Mapped[str | None] = mapped_column(String(26), nullable=True)
    MEDIA_TYPE: Mapped[str] = mapped_column(String(32), default="")
    SEASON_NUMBER: Mapped[int | None] = mapped_column(Integer, nullable=True)
    EPISODE_NUMBER: Mapped[int | None] = mapped_column(Integer, nullable=True)
    EPISODE_END: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ACTOR_USER_ID: Mapped[int | None] = mapped_column(Integer, nullable=True)
    OWNER_USER_ID: Mapped[int | None] = mapped_column(Integer, nullable=True)
    TRACE_ID: Mapped[str | None] = mapped_column(String(64), nullable=True)
    RUN_ID: Mapped[str | None] = mapped_column(String(64), nullable=True)
    REASON: Mapped[str | None] = mapped_column(String(255), nullable=True)
    PAYLOAD: Mapped[str | None] = mapped_column(Text, nullable=True)
    OCCURRED_AT: Mapped[str] = mapped_column(String(20), default="")
    CREATED_AT: Mapped[str] = mapped_column(String(20), default="")


class TRANSFERUNKNOWN(Base):
    __tablename__ = "TRANSFER_UNKNOWN"
    __table_args__ = (Index("INDX_TRANSFER_UNKNOWN_PATH_STATE", "PATH", "STATE"),)

    ID: Mapped[int] = mapped_column(Integer, Sequence("ID"), primary_key=True)
    PATH: Mapped[str] = mapped_column(String(512), index=True)
    DEST: Mapped[str] = mapped_column(String(255))
    MODE: Mapped[str] = mapped_column(String(255))
    STATE: Mapped[str] = mapped_column(String(10), index=True)


# 兼容旧测试/插件导入；新代码统一使用 TRANSFERLEDGER。
TRANSFERHISTORY = TRANSFERLEDGER
