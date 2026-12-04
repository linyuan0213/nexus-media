"""
搜索结果模型
包含: 搜索结果信息
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Float, Index, Integer, Sequence, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base


class SEARCHRESULTINFO(Base):
    __tablename__ = "SEARCH_RESULT_INFO"
    __table_args__ = (
        Index("ix_search_result_user_id", "USER_ID"),
        # 使用前缀索引避免超过 MySQL InnoDB utf8mb4 3072 字节限制
        Index(
            "uq_search_pageurl_site_session",
            "PAGEURL",
            "SITE",
            "SEARCH_SESSION_ID",
            unique=True,
            mysql_length={"PAGEURL": 191},
        ),
    )

    ID: Mapped[int] = mapped_column(Integer, Sequence("ID"), primary_key=True)
    # 既有列（migration t1u2v3w4x5y6）：字符串用户标识，索引名沿用历史命名
    USER_ID: Mapped[str | None] = mapped_column(String(64), nullable=True)
    TORRENT_NAME: Mapped[str] = mapped_column(String(255))
    ENCLOSURE: Mapped[str] = mapped_column(String(8192), default="", server_default="")
    DESCRIPTION: Mapped[str] = mapped_column(Text, default="")
    TYPE: Mapped[str] = mapped_column(String(255))
    TITLE: Mapped[str] = mapped_column(String(255))
    YEAR: Mapped[str] = mapped_column(String(255))
    # 旧显示列；业务查询统一使用数值列
    SEASON: Mapped[str] = mapped_column(String(255))
    EPISODE: Mapped[str] = mapped_column(String(255))
    ES_STRING: Mapped[str] = mapped_column(String(255))
    SEASON_NUMBER: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    EPISODE_NUMBER: Mapped[int | None] = mapped_column(Integer, nullable=True)
    EPISODE_END: Mapped[int | None] = mapped_column(Integer, nullable=True)
    VOTE: Mapped[str] = mapped_column(String(255))
    IMAGE: Mapped[str] = mapped_column(String(255))
    POSTER: Mapped[str] = mapped_column(String(255))
    TMDBID: Mapped[str] = mapped_column(String(255))
    OVERVIEW: Mapped[str] = mapped_column(Text)
    RES_TYPE: Mapped[str] = mapped_column(String(255))
    RES_ORDER: Mapped[str] = mapped_column(String(255))
    SIZE: Mapped[int] = mapped_column(BigInteger)
    SEEDERS: Mapped[int] = mapped_column(Integer, index=True)
    PEERS: Mapped[int] = mapped_column(Integer)
    SITE: Mapped[str] = mapped_column(String(255))
    SITE_ORDER: Mapped[str] = mapped_column(String(255))
    PAGEURL: Mapped[str] = mapped_column(String(512), default="")
    OTHERINFO: Mapped[str] = mapped_column(Text, default="")
    UPLOAD_VOLUME_FACTOR: Mapped[float] = mapped_column(Float, default=1.0)
    DOWNLOAD_VOLUME_FACTOR: Mapped[float] = mapped_column(Float, default=1.0)
    NOTE: Mapped[str] = mapped_column(Text, default="")
    SEARCH_SESSION_ID: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    IDENTITY_ID: Mapped[str | None] = mapped_column(String(26), index=True, nullable=True)
    ANCHOR_PROVIDER: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ANCHOR_EXTERNAL_ID: Mapped[str | None] = mapped_column(String(255), nullable=True)
    CONTENT_PROFILE: Mapped[str | None] = mapped_column(String(64), nullable=True)
    METADATA_POLICY: Mapped[str | None] = mapped_column(String(64), nullable=True)
    NAMING_PROFILE: Mapped[str | None] = mapped_column(String(64), nullable=True)
    CREATED_AT: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, nullable=False)
