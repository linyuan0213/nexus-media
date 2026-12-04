"""
转移领域实体
定义TransferHistory/TransferUnknown/TransferBlacklist的领域模型
"""

import os
from dataclasses import dataclass, fields
from typing import Any, Optional

from app.domain.media_ref import canonical_metadata_ref, is_tmdb_media
from app.domain.season import parse_season_episode, season_episode_label
from app.utils.transfer_ledger import encode_ledger_id


@dataclass
class TransferHistoryEntity:
    """转移历史实体"""

    id: int
    mode: str
    media_type: str
    category: str
    tmdb_id: int
    title: str
    year: str
    season_episode: str
    source: str
    source_path: str
    source_filename: str
    dest: str
    dest_path: str
    dest_filename: str
    date: str
    poster: str | None = None
    dst_backend: str | None = None
    identity_id: str | None = None
    series_key: str | None = None
    anchor_provider: str | None = None
    anchor_external_id: str | None = None
    content_profile: str | None = None
    source_state: str | None = None
    source_deleted_at: str | None = None
    dest_state: str | None = None
    dest_deleted_at: str | None = None
    files_checked_at: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    episode_end: int | None = None

    @property
    def is_renamed(self) -> bool:
        """文件是否被重命名"""
        return self.source_filename != self.dest_filename

    @property
    def source_ext(self) -> str:
        """源文件扩展名"""
        return os.path.splitext(self.source_filename)[1].lower()

    @property
    def dest_ext(self) -> str:
        """目标文件扩展名"""
        return os.path.splitext(self.dest_filename)[1].lower()

    @property
    def is_same_drive(self) -> bool:
        """源和目标是否在同一盘（简单字符串前缀判断）"""
        if not self.source_path or not self.dest_path:
            return False
        try:
            common = os.path.commonpath([os.path.abspath(self.source_path), os.path.abspath(self.dest_path)])
        except ValueError:
            return False
        return bool(common and common != os.path.sep)

    @property
    def is_season_pack(self) -> bool:
        """是否为整季包（无具体集号）"""
        if self.episode_number is not None:
            return False
        season, episode, _ = parse_season_episode(self.season_episode)
        return season is not None and episode is None

    @classmethod
    def from_orm(cls, orm_model) -> Optional["TransferHistoryEntity"]:
        if orm_model is None:
            return None
        return cls(
            id=orm_model.ID,
            mode=orm_model.MODE or "",
            media_type=orm_model.TYPE or "",
            category=orm_model.CATEGORY or "",
            tmdb_id=orm_model.TMDBID or 0,
            title=orm_model.TITLE or "",
            year=orm_model.YEAR or "",
            season_episode=orm_model.SEASON_EPISODE or "",
            source=orm_model.SOURCE or "",
            source_path=orm_model.SOURCE_PATH or "",
            source_filename=orm_model.SOURCE_FILENAME or "",
            dest=orm_model.DEST or "",
            dest_path=orm_model.DEST_PATH or "",
            dest_filename=orm_model.DEST_FILENAME or "",
            date=orm_model.DATE or "",
            poster=getattr(orm_model, "POSTER", None),
            dst_backend=getattr(orm_model, "DST_BACKEND", None),
            identity_id=getattr(orm_model, "IDENTITY_ID", None),
            series_key=getattr(orm_model, "SERIES_KEY", None),
            anchor_provider=getattr(orm_model, "ANCHOR_PROVIDER", None),
            anchor_external_id=getattr(orm_model, "ANCHOR_EXTERNAL_ID", None),
            content_profile=getattr(orm_model, "CONTENT_PROFILE", None),
            source_state=getattr(orm_model, "SOURCE_STATE", None),
            source_deleted_at=getattr(orm_model, "SOURCE_DELETED_AT", None),
            dest_state=getattr(orm_model, "DEST_STATE", None),
            dest_deleted_at=getattr(orm_model, "DEST_DELETED_AT", None),
            files_checked_at=getattr(orm_model, "FILES_CHECKED_AT", None),
            season_number=getattr(orm_model, "SEASON_NUMBER", None),
            episode_number=getattr(orm_model, "EPISODE_NUMBER", None),
            episode_end=getattr(orm_model, "EPISODE_END", None),
        )

    @classmethod
    def from_ledger(cls, orm_model) -> Optional["TransferHistoryEntity"]:
        """从统一转移账本映射为历史实体；ID 使用偏移命名空间."""
        if orm_model is None:
            return None
        season_number = getattr(orm_model, "SEASON_NUMBER", None)
        episode_number = getattr(orm_model, "EPISODE_NUMBER", None)
        episode_end = getattr(orm_model, "EPISODE_END", None)
        origin = str(getattr(orm_model, "ORIGIN", "") or "")
        return cls(
            id=encode_ledger_id(getattr(orm_model, "ID", 0)),
            mode=getattr(orm_model, "MODE", None) or "",
            media_type=getattr(orm_model, "MEDIA_TYPE", None) or "",
            category=getattr(orm_model, "CATEGORY", None) or "",
            tmdb_id=int(getattr(orm_model, "TMDBID", 0) or 0),
            title=getattr(orm_model, "TITLE", None) or "",
            year=getattr(orm_model, "YEAR", None) or "",
            season_episode=season_episode_label(season_number, episode_number, episode_end),
            source=getattr(orm_model, "SOURCE", None) or ("目录同步" if origin == "directory_sync" else ""),
            source_path=getattr(orm_model, "SOURCE_PATH", None) or "",
            source_filename=getattr(orm_model, "SOURCE_FILENAME", None) or "",
            dest=getattr(orm_model, "DEST_PATH", None) or "",
            dest_path=getattr(orm_model, "DEST_PATH", None) or "",
            dest_filename=getattr(orm_model, "DEST_FILENAME", None) or "",
            date=getattr(orm_model, "LAST_AT", None) or getattr(orm_model, "FIRST_AT", None) or "",
            poster=getattr(orm_model, "POSTER", None),
            dst_backend=getattr(orm_model, "DEST_BACKEND", None),
            identity_id=getattr(orm_model, "IDENTITY_ID", None),
            series_key=getattr(orm_model, "SERIES_KEY", None),
            anchor_provider=getattr(orm_model, "ANCHOR_PROVIDER", None),
            anchor_external_id=getattr(orm_model, "ANCHOR_EXTERNAL_ID", None),
            content_profile=getattr(orm_model, "CONTENT_PROFILE", None),
            source_state=getattr(orm_model, "SOURCE_STATE", None),
            source_deleted_at=getattr(orm_model, "SOURCE_DELETED_AT", None),
            dest_state=getattr(orm_model, "DEST_STATE", None),
            dest_deleted_at=getattr(orm_model, "DEST_DELETED_AT", None),
            files_checked_at=getattr(orm_model, "FILES_CHECKED_AT", None),
            season_number=season_number,
            episode_number=episode_number,
            episode_end=episode_end,
        )

    def __getattr__(self, name: str) -> Any:
        """兼容旧代码的大写属性访问"""
        lower_name = name.lower()
        if lower_name in {f.name for f in fields(self)}:
            return getattr(self, lower_name)
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    def as_dict(self) -> dict[str, Any]:
        return self.to_dict()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mode": self.mode,
            "type": self.media_type,
            "category": self.category,
            "tmdbid": self.tmdb_id if is_tmdb_media(self) else "",
            "metadata_ref": canonical_metadata_ref(self),
            "title": self.title,
            "year": self.year,
            "season_episode": self.season_episode,
            "season_number": self.season_number,
            "episode_number": self.episode_number,
            "episode_end": self.episode_end,
            "source": self.source,
            "source_path": self.source_path,
            "source_filename": self.source_filename,
            "dest": self.dest,
            "dest_path": self.dest_path,
            "dest_filename": self.dest_filename,
            "date": self.date,
            "poster": self.poster,
            "identity_id": self.identity_id,
            "anchor_provider": self.anchor_provider,
            "anchor_external_id": self.anchor_external_id,
            "content_profile": self.content_profile,
            "source_state": self.source_state,
            "source_deleted_at": self.source_deleted_at,
            "dest_state": self.dest_state,
            "dest_deleted_at": self.dest_deleted_at,
            "files_checked_at": self.files_checked_at,
        }


@dataclass
class TransferUnknownEntity:
    """未知转移记录实体"""

    id: int
    path: str
    dest: str
    mode: str
    state: str

    @classmethod
    def from_orm(cls, orm_model) -> Optional["TransferUnknownEntity"]:
        if orm_model is None:
            return None
        return cls(
            id=orm_model.ID,
            path=orm_model.PATH or "",
            dest=orm_model.DEST or "",
            mode=orm_model.MODE or "",
            state=orm_model.STATE or "",
        )

    def __getattr__(self, name: str) -> Any:
        """兼容旧代码的大写属性访问"""
        lower_name = name.lower()
        if lower_name in {f.name for f in fields(self)}:
            return getattr(self, lower_name)
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "dest": self.dest,
            "mode": self.mode,
            "state": self.state,
        }


@dataclass
class TransferBlacklistEntity:
    """转移黑名单实体"""

    id: int
    path: str

    @classmethod
    def from_orm(cls, orm_model) -> Optional["TransferBlacklistEntity"]:
        if orm_model is None:
            return None
        return cls(id=orm_model.ID, path=orm_model.PATH or "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
        }
