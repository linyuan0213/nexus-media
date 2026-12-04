"""Transfer Repository

转移/同步读路径统一基于 TRANSFER_LEDGER + TRANSFER_EVENT。
TRANSFER_HISTORY / TRANSFER_BLACKLIST / SYNC_HISTORY 仅由迁移期脚本读取，
应用运行期不再依赖旧表。
"""

import datetime
import os.path
import time
from enum import Enum
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError

from app.db.models import TRANSFEREVENT, TRANSFERLEDGER, TRANSFERUNKNOWN
from app.db.repositories.base_repository import BaseRepository
from app.db.repositories.episode_progress import contiguous_episode_numbers
from app.db.repositories.identity_resolver import IdentityResolver
from app.domain.media_types import ProviderMediaType
from app.domain.season import parse_season_episode, season_episode_label, season_number
from app.schemas.media import TransferMediaDTO
from app.utils.string_utils import StringUtils
from app.utils.transfer_ledger import (
    decode_ledger_id,
    ledger_key,
    normalize_path,
    placement_keys,
)

# 业务历史/同步账本来源；黑名单 marker 不参与统计和历史列表。
BUSINESS_ORIGINS = ("transfer", "directory_sync")
BLACKLIST_ORIGIN = "blacklist"


class TransferRepository(BaseRepository):
    """转移历史仓储（账本事实源）."""

    def _identity_for_media(self, media_info: Any, title: str | None) -> str:
        return IdentityResolver().resolve_media(media_info, allow_local=True).identity_id

    @staticmethod
    def _path_keys(path: str, backend: str = "local") -> tuple[str, str, str]:
        full = normalize_path(path)
        return placement_keys(
            source_backend=backend,
            source_path=os.path.dirname(full),
            source_filename=os.path.basename(full),
            dest_backend="blacklist",
            dest_path="",
            dest_filename="",
        )

    @staticmethod
    def _blacklist_key(path: str, backend: str = "local") -> tuple[str, str]:
        full = normalize_path(path)
        src_key = placement_keys(
            source_backend=backend,
            source_path=os.path.dirname(full),
            source_filename=os.path.basename(full),
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        return src_key, ledger_key(BLACKLIST_ORIGIN, src_key)

    @staticmethod
    def _ledger_id(logid: int | None) -> int | None:
        """仅接受账本偏移 ID；旧表 ID 不再映射到账本自增 ID."""
        return decode_ledger_id(logid)

    # ==================== 去重 / 目标存在性 ====================

    def is_transfer_history_exists(
        self, source_path: str, source_filename: str, dest_path: str, dest_filename: str
    ) -> bool:
        """查询识别转移记录是否存在."""
        if not source_path or not source_filename or not dest_path or not dest_filename:
            return False
        _, _, key = placement_keys(
            source_backend="local",
            source_path=source_path,
            source_filename=source_filename,
            dest_backend="local",
            dest_path=dest_path,
            dest_filename=dest_filename,
        )
        with self.readonly() as db:
            return db.query(TRANSFERLEDGER.ID).filter(TRANSFERLEDGER.LEDGER_KEY == key).first() is not None

    def get_present_destination_rows(
        self,
        source_path: str,
        source_filename: str | None = None,
    ) -> list[TRANSFERLEDGER]:
        """同一源文件仍未标记删除的转移记录（目标是否真实存在由调用方校验）."""
        path = normalize_path(str(source_path or ""))
        if not path:
            return []
        with self.readonly() as db:
            query = db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN.in_(BUSINESS_ORIGINS),
                TRANSFERLEDGER.SOURCE_PATH == path,
                TRANSFERLEDGER.DEST_FILENAME.isnot(None),
                TRANSFERLEDGER.DEST_FILENAME != "",
                TRANSFERLEDGER.USER_DELETED_DEST_AT.is_(None),
                or_(
                    TRANSFERLEDGER.DEST_STATE.is_(None),
                    TRANSFERLEDGER.DEST_STATE.notin_(("missing", "deleted")),
                ),
            )
            if source_filename:
                query = query.filter(TRANSFERLEDGER.SOURCE_FILENAME == str(source_filename))
            return query.all()

    def has_present_destination(
        self,
        source_path: str,
        source_filename: str | None = None,
    ) -> bool:
        """同一源文件已有成功转移记录时，才跳过重复转移."""
        return bool(self.get_present_destination_rows(source_path, source_filename))

    def update_transfer_history_date(
        self, source_path: str, source_filename: str, dest_path: str, dest_filename: str, date: str
    ) -> None:
        """更新历史转移记录时间."""
        _, _, key = placement_keys(
            source_backend="local",
            source_path=source_path,
            source_filename=source_filename,
            dest_backend="local",
            dest_path=dest_path,
            dest_filename=dest_filename,
        )
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.LEDGER_KEY == key).update({"LAST_AT": date})

    def update_transfer_history_poster(self, logid: int | None, poster: str) -> None:
        """回填账本海报，后续列表直接读库."""
        ledger_id = self._ledger_id(logid)
        if ledger_id is None or not poster:
            return
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ID == ledger_id).update({"POSTER": poster})

    def update_transfer_file_state(
        self,
        logid: int,
        *,
        source_state: str | None = None,
        source_deleted_at: str | None = None,
        dest_state: str | None = None,
        dest_deleted_at: str | None = None,
        files_checked_at: str | None = None,
    ) -> None:
        """更新账本记录关联文件的持久化状态."""
        ledger_id = self._ledger_id(logid)
        if ledger_id is None:
            return
        values: dict[Any, Any] = {}
        if source_state is not None:
            values["SOURCE_STATE"] = source_state
        if source_deleted_at is not None:
            values["SOURCE_DELETED_AT"] = source_deleted_at or None
        if dest_state is not None:
            values["DEST_STATE"] = dest_state
        if dest_deleted_at is not None:
            values["DEST_DELETED_AT"] = dest_deleted_at or None
        if files_checked_at is not None:
            values["FILES_CHECKED_AT"] = files_checked_at
        if not values:
            return
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ID == ledger_id).update(values)

    def update_ledger_checked_at(self, ledger_id: int, at: str) -> None:
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ID == int(ledger_id)).update({"FILES_CHECKED_AT": at})

    # ==================== 写入历史 ====================

    def insert_transfer_history(
        self,
        in_from: Enum,
        rmt_mode: str,
        in_path: str,
        out_path: str,
        dest: str,
        media_info: TransferMediaDTO,
        dst_backend: str | None = None,
        src_backend: str | None = None,
    ) -> None:
        """写入识别转移账本与事件（幂等）."""
        if not media_info or not in_path:
            return

        in_path = normalize_path(in_path)
        source_path = os.path.dirname(in_path)
        source_filename = os.path.basename(in_path)

        if out_path:
            outpath = normalize_path(out_path)
            dest_path = os.path.dirname(outpath)
            dest_filename = os.path.basename(outpath)
        else:
            dest_path = ""
            dest_filename = ""

        season_no = getattr(media_info, "season_number", None)
        episode_no = getattr(media_info, "episode_number", None)
        episode_end = getattr(media_info, "episode_end", None)
        if season_no is None and episode_no is None:
            season_no, episode_no, episode_end = parse_season_episode(media_info.season_episode)
        elif episode_no is not None and episode_end is None:
            episode_end = episode_no
        season_episode = season_episode_label(season_no, episode_no, episode_end) or media_info.season_episode

        backend_key = dst_backend or "local"
        source_backend_key = src_backend or "local"
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
        title = media_info.title
        display_source = StringUtils.resolve_in_from_display(in_from)

        with self.session() as db:
            row, event_type = self._upsert_ledger(
                db,
                source_backend=source_backend_key,
                source_path=source_path,
                source_filename=source_filename,
                dest_backend=backend_key,
                dest_path=dest_path,
                dest_filename=dest_filename,
                media_info=media_info,
                season_no=season_no,
                episode_no=episode_no,
                episode_end=episode_end,
                mode=rmt_mode or "",
                origin="transfer",
                at=at,
                existing_event_type="transfer.adopted",
                source_display=display_source,
                category=media_info.category,
                season_episode=season_episode,
                title=title,
            )
            self._append_event(db, row, event_type, at, media_info=media_info)

    # ==================== 账本读写辅助 ====================

    def get_ledger_destinations(
        self,
        source_path: str,
        source_filename: str,
        source_backend: str = "local",
    ) -> list[tuple[str, str, str]]:
        """返回该源文件在账本中的有效目标."""
        src_key = placement_keys(
            source_backend=source_backend,
            source_path=source_path,
            source_filename=source_filename,
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        with self.readonly() as db:
            rows = (
                db.query(TRANSFERLEDGER)
                .filter(
                    TRANSFERLEDGER.ORIGIN.in_(BUSINESS_ORIGINS),
                    TRANSFERLEDGER.SOURCE_KEY == src_key,
                    TRANSFERLEDGER.USER_DELETED_DEST_AT.is_(None),
                    TRANSFERLEDGER.DEST_FILENAME.isnot(None),
                    TRANSFERLEDGER.DEST_FILENAME != "",
                )
                .all()
            )
        return [
            (
                os.path.join(str(row.DEST_PATH or ""), str(row.DEST_FILENAME or "")),
                str(row.DEST_BACKEND or "local"),
                str(row.DEST_STATE or ""),
            )
            for row in rows
            if str(row.DEST_STATE or "").lower() != "deleted"
        ]

    def _upsert_ledger(
        self,
        db,
        *,
        source_backend: str,
        source_path: str,
        source_filename: str,
        dest_backend: str,
        dest_path: str,
        dest_filename: str,
        media_info: TransferMediaDTO | None = None,
        season_no: int | None = None,
        episode_no: int | None = None,
        episode_end: int | None = None,
        mode: str = "",
        origin: str = "transfer",
        at: str = "",
        existing_event_type: str = "transfer.adopted",
        source_display: str = "",
        category: str = "",
        season_episode: str = "",
        title: str = "",
        kind: str | None = None,
    ) -> tuple[TRANSFERLEDGER, str]:
        """Upsert 账本行；返回行与本次应写入的事件类型."""
        src_key, dst_key, key = placement_keys(
            source_backend=source_backend,
            source_path=source_path,
            source_filename=source_filename,
            dest_backend=dest_backend,
            dest_path=dest_path,
            dest_filename=dest_filename,
        )
        row = db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.LEDGER_KEY == key).first()
        is_dir_target = not dest_filename or not os.path.splitext(str(dest_filename))[1]
        resolved_kind = kind or ("dir" if is_dir_target else "file")
        values: dict[str, Any] = {
            "SOURCE_PATH": normalize_path(source_path),
            "SOURCE_FILENAME": source_filename or "",
            "SOURCE_BACKEND": source_backend or "local",
            "DEST_PATH": normalize_path(dest_path),
            "DEST_FILENAME": dest_filename or "",
            "DEST_BACKEND": dest_backend or "local",
            "ORIGIN": origin,
            "MODE": mode or "",
            "KIND": resolved_kind,
            "SOURCE": source_display or "",
            "CATEGORY": category or "",
            "MEDIA_TYPE": (media_info.type_value if media_info else ""),
            "TITLE": title or (media_info.title if media_info else ""),
            "YEAR": (media_info.year if media_info else ""),
            "TMDBID": int(media_info.tmdb_id) if media_info and str(media_info.tmdb_id or "").isdigit() else 0,
            "IDENTITY_ID": self._identity_for_media(media_info, media_info.title) if media_info else None,
            "SERIES_KEY": getattr(media_info, "series_key", None) if media_info else None,
            "ANCHOR_PROVIDER": getattr(media_info, "anchor_provider", None) if media_info else None,
            "ANCHOR_EXTERNAL_ID": getattr(media_info, "anchor_external_id", None) if media_info else None,
            "CONTENT_PROFILE": getattr(media_info, "content_profile", None) if media_info else None,
            "SEASON_NUMBER": season_no,
            "EPISODE_NUMBER": episode_no,
            "EPISODE_END": episode_end,
            "SOURCE_STATE": "present",
            "DEST_STATE": "present" if dest_filename else "unknown",
            "LAST_AT": at,
        }
        if media_info is not None and getattr(media_info, "poster", ""):
            values["POSTER"] = media_info.poster
        if row is None:
            row = TRANSFERLEDGER(
                LEDGER_KEY=key,
                SOURCE_KEY=src_key,
                DEST_KEY=dst_key,
                FIRST_AT=at,
                PLACEMENT_COUNT=1,
                ROLE="primary",
                **values,
            )
            db.add(row)
            db.flush()
            return row, ("transfer.completed" if origin == "transfer" else "sync.completed")
        for field, value in values.items():
            if value is not None:
                setattr(row, field, value)
        row.PLACEMENT_COUNT = int(row.PLACEMENT_COUNT or 0) + 1
        return row, (existing_event_type if origin == "transfer" else "sync.completed")

    def _append_event(
        self,
        db,
        row: TRANSFERLEDGER,
        event_type: str,
        at: str,
        *,
        media_info: TransferMediaDTO | None = None,
        reason: str | None = None,
    ) -> None:
        event_key = ledger_key(row.LEDGER_KEY, event_type, at)
        if db.query(TRANSFEREVENT).filter(TRANSFEREVENT.EVENT_KEY == event_key).count():
            return
        db.add(
            TRANSFEREVENT(
                EVENT_KEY=event_key,
                LEDGER_ID=row.ID,
                LEDGER_KEY=row.LEDGER_KEY,
                EVENT_TYPE=event_type,
                STATUS="succeeded",
                ORIGIN=row.ORIGIN or "",
                MODE=row.MODE or "",
                KIND=row.KIND or "file",
                SOURCE_KEY=row.SOURCE_KEY,
                SOURCE_BACKEND=row.SOURCE_BACKEND,
                SOURCE_PATH=row.SOURCE_PATH,
                SOURCE_FILENAME=row.SOURCE_FILENAME,
                DEST_KEY=row.DEST_KEY,
                DEST_BACKEND=row.DEST_BACKEND,
                DEST_PATH=row.DEST_PATH,
                DEST_FILENAME=row.DEST_FILENAME,
                IDENTITY_ID=row.IDENTITY_ID,
                MEDIA_TYPE=row.MEDIA_TYPE,
                SEASON_NUMBER=row.SEASON_NUMBER,
                EPISODE_NUMBER=row.EPISODE_NUMBER,
                EPISODE_END=row.EPISODE_END,
                REASON=reason,
                OCCURRED_AT=at,
                CREATED_AT=at,
            )
        )

    @staticmethod
    def _apply_ledger_file_state(
        row: TRANSFERLEDGER,
        target: str,
        state: str,
        at: str,
        *,
        user_deleted: bool = False,
    ) -> str:
        """更新单行账本文件状态，返回需要记录的事件类型."""
        if target == "source":
            row.SOURCE_STATE = state
            row.SOURCE_DELETED_AT = None if state == "present" else at
            return "source.restored" if state == "present" else "source.deleted.user"
        row.DEST_STATE = state
        row.DEST_DELETED_AT = None if state == "present" else at
        if user_deleted and state == "deleted":
            row.USER_DELETED_DEST_AT = at
            return "dest.deleted.user"
        if state == "present":
            return "dest.restored"
        return "dest.deleted.external"

    def purge_ledger_by_dest(self, dest_path: str, dest_filename: str, at: str) -> None:
        """只隐藏账本记录，不改变物理事实和去重."""
        with self.session() as db:
            rows = (
                db.query(TRANSFERLEDGER)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.DEST_PATH == normalize_path(dest_path),
                    TRANSFERLEDGER.DEST_FILENAME == dest_filename,
                )
                .all()
            )
            for row in rows:
                row.PURGED_AT = at
                self._append_event(db, row, "record.purged", at)

    def update_ledger_file_state(
        self,
        dest_path: str,
        dest_filename: str,
        target: str,
        state: str,
        at: str,
        *,
        user_deleted: bool = False,
    ) -> None:
        """同步历史状态到账本，并记录删除/恢复事件."""
        with self.session() as db:
            rows = (
                db.query(TRANSFERLEDGER)
                .filter(
                    TRANSFERLEDGER.ORIGIN.in_(BUSINESS_ORIGINS),
                    TRANSFERLEDGER.DEST_PATH == normalize_path(dest_path),
                    TRANSFERLEDGER.DEST_FILENAME == dest_filename,
                )
                .all()
            )
            for row in rows:
                event_type = self._apply_ledger_file_state(row, target, state, at, user_deleted=user_deleted)
                self._append_event(db, row, event_type, at)

    def update_ledger_file_state_by_id(
        self,
        ledger_id: int,
        target: str,
        state: str,
        at: str,
        *,
        user_deleted: bool = False,
    ) -> None:
        """按账本 ID 精确同步文件状态，避免同目标多行被误伤."""
        with self.session() as db:
            row = db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ID == int(ledger_id)).first()
            if row is None:
                return
            event_type = self._apply_ledger_file_state(row, target, state, at, user_deleted=user_deleted)
            self._append_event(db, row, event_type, at)

    def purge_ledger_by_id(self, ledger_id: int, at: str) -> bool:
        """按账本 ID 只隐藏历史记录，不删除物理事实和去重信息."""
        with self.session() as db:
            row = db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ID == int(ledger_id)).first()
            if row is None:
                return False
            if row.PURGED_AT:
                return True
            row.PURGED_AT = at
            self._append_event(db, row, "record.purged", at)
            self._delete_blacklist_marker(db, os.path.join(row.SOURCE_PATH or "", row.SOURCE_FILENAME or ""))
            return True

    def purge_all_ledger_history(self, at: str) -> int:
        """清空识别历史时隐藏全部账本转移记录，保留事件与物理事实."""
        with self.session() as db:
            rows = (
                db.query(TRANSFERLEDGER)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.PURGED_AT.is_(None),
                )
                .all()
            )
            for row in rows:
                row.PURGED_AT = at
                self._append_event(db, row, "record.purged", at)
            return len(rows)

    # ==================== 历史查询 ====================

    def get_transfer_history(
        self, search: str | None, page: int, rownum: int, media_type: str | None = None
    ) -> tuple[int, list[TRANSFERLEDGER]]:
        """查询识别转移记录（分页，账本唯一读源）."""
        return self.get_ledger_history(search, page, rownum, media_type)

    def ledger_history_available(self) -> bool:
        """账本是否存在可展示的转移记录（兼容旧调用）."""
        with self.readonly() as db:
            return (
                db.query(TRANSFERLEDGER.ID)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.PURGED_AT.is_(None),
                )
                .first()
                is not None
            )

    def get_ledger_history(
        self, search: str | None, page: int, rownum: int, media_type: str | None = None
    ) -> tuple[int, list[TRANSFERLEDGER]]:
        """账本分页查询识别历史，字段与旧表列表保持同构."""
        begin_pos = 0 if int(page) == 1 else (int(page) - 1) * int(rownum)
        with self.readonly() as db:
            query = db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN == "transfer",
                TRANSFERLEDGER.PURGED_AT.is_(None),
            )
            if search:
                pattern = f"%{search}%"
                query = query.filter(
                    or_(
                        TRANSFERLEDGER.SOURCE_FILENAME.like(pattern),
                        TRANSFERLEDGER.TITLE.like(pattern),
                    )
                )
            if media_type:
                query = query.filter(TRANSFERLEDGER.MEDIA_TYPE == media_type)
            count = query.count()
            data = (
                query.order_by(TRANSFERLEDGER.LAST_AT.desc(), TRANSFERLEDGER.ID.desc())
                .limit(int(rownum))
                .offset(begin_pos)
                .all()
            )
            return count, data

    def get_ledger_info_by_id(self, ledger_id: int | None) -> TRANSFERLEDGER | None:
        """按账本自增 ID 查询单条转移记录."""
        if ledger_id is None:
            return None
        with self.readonly() as db:
            return db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ID == int(ledger_id)).first()

    def get_transfer_info_by_dest_path(self, dest_path: str, filename: str | None = None) -> list[TRANSFERLEDGER]:
        """按转移目标路径查询记录，供无 TMDB 的豆瓣/BGM 自动删除使用."""
        path = normalize_path(dest_path)
        name = str(filename or "").strip()
        with self.readonly() as db:
            base = db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ORIGIN == "transfer")
            if name:
                return base.filter(
                    TRANSFERLEDGER.DEST_PATH == os.path.dirname(path),
                    TRANSFERLEDGER.DEST_FILENAME == name,
                ).all()
            exact = base.filter(TRANSFERLEDGER.DEST_PATH == path).all()
            if exact:
                return exact
            return base.filter(TRANSFERLEDGER.DEST_PATH.startswith(path.rstrip("/") + "/")).all()

    def get_existing_external_ids(self, external_ids: list[str]) -> set[str]:
        """按外部 ID 跨 provider 查询转移成功记录（订阅/转移 provider 可能不同）."""
        values = {str(item or "").strip() for item in external_ids if str(item or "").strip()}
        if not values:
            return set()
        with self.readonly() as db:
            rows = (
                db.query(TRANSFERLEDGER.ANCHOR_EXTERNAL_ID)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.PURGED_AT.is_(None),
                    TRANSFERLEDGER.ANCHOR_EXTERNAL_ID.in_(sorted(values)),
                    or_(
                        TRANSFERLEDGER.DEST_STATE.is_(None),
                        TRANSFERLEDGER.DEST_STATE.notin_(("missing", "deleted")),
                    ),
                )
                .distinct()
                .all()
            )
        return {str(item[0] or "") for item in rows if item and item[0]}

    def get_existing_anchors(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        """批量查询已入库的内容锚点，供探索页标记使用."""
        normalized = {
            (str(provider).strip(), str(external).strip())
            for provider, external in pairs
            if str(provider or "").strip() and str(external or "").strip()
        }
        if not normalized:
            return set()
        conditions = [
            and_(
                TRANSFERLEDGER.ANCHOR_PROVIDER == provider,
                TRANSFERLEDGER.ANCHOR_EXTERNAL_ID == external,
            )
            for provider, external in normalized
        ]
        with self.readonly() as db:
            rows = (
                db.query(TRANSFERLEDGER.ANCHOR_PROVIDER, TRANSFERLEDGER.ANCHOR_EXTERNAL_ID)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.PURGED_AT.is_(None),
                    or_(*conditions),
                    or_(
                        TRANSFERLEDGER.DEST_STATE.is_(None),
                        TRANSFERLEDGER.DEST_STATE.notin_(("missing", "deleted")),
                    ),
                )
                .all()
            )
        return {(str(provider), str(external)) for provider, external in rows}

    def get_existing_identity_ids(self, identity_ids: list[str]) -> set[str]:
        """批量查询已入库的媒体身份 ID，供探索页跨 provider 锚点兜底."""
        normalized = {str(item).strip() for item in identity_ids if str(item or "").strip()}
        if not normalized:
            return set()
        with self.readonly() as db:
            rows = (
                db.query(TRANSFERLEDGER.IDENTITY_ID)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.PURGED_AT.is_(None),
                    TRANSFERLEDGER.IDENTITY_ID.in_(list(normalized)),
                )
                .distinct()
                .all()
            )
        return {str(row[0]) for row in rows if row[0]}

    def get_transfer_info_by_id(self, logid: int | None) -> TRANSFERLEDGER | None:
        """据 logid 查询账本记录（兼容偏移 ID）."""
        ledger_id = self._ledger_id(logid)
        if ledger_id is None:
            return None
        return self.get_ledger_info_by_id(ledger_id)

    def get_transfer_info_by(
        self, tmdbid: int | None, season: object | None = None, season_episode: object | None = None
    ) -> list[TRANSFERLEDGER] | None:
        """据 tmdbid、season、season_episode 查询转移记录（季集比较使用数值列）."""
        if not tmdbid:
            return None
        with self.readonly() as db:
            base = db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN == "transfer",
                TRANSFERLEDGER.TMDBID == int(tmdbid),
            )
            if not season and not season_episode:
                return base.all()
            if season_episode:
                season_no, episode_no, episode_end = parse_season_episode(season_episode)
                query = base
                if season_no is not None:
                    query = query.filter(TRANSFERLEDGER.SEASON_NUMBER == season_no)
                if episode_no is not None:
                    query = query.filter(TRANSFERLEDGER.EPISODE_NUMBER == episode_no)
                if episode_end is not None:
                    query = query.filter(TRANSFERLEDGER.EPISODE_END == episode_end)
                return query.all()
            season_no = season_number(season)
            if season_no is not None:
                return base.filter(TRANSFERLEDGER.SEASON_NUMBER == season_no).all()
            return []

    def get_transfer_info_by_ref(
        self,
        ref: str,
        season: object | None = None,
        season_episode: object | None = None,
        media_type: str | None = None,
    ) -> list[TRANSFERLEDGER] | None:
        """按统一引用查询转移记录（季集比较使用数值列）."""
        value = str(ref or "").strip()
        if not value:
            return None
        with self.readonly() as db:
            query = db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ORIGIN == "transfer")
            if value.startswith("id:"):
                query = query.filter(TRANSFERLEDGER.IDENTITY_ID == value[3:])
            elif ":" in value:
                provider, external = value.split(":", 1)
                query = query.filter(
                    TRANSFERLEDGER.ANCHOR_PROVIDER == provider,
                    TRANSFERLEDGER.ANCHOR_EXTERNAL_ID == external,
                )
            elif value.isdigit():
                query = query.filter(TRANSFERLEDGER.TMDBID == int(value))
            else:
                return None
            if media_type:
                types = {str(media_type)}
                if str(media_type) == "anime":
                    types.add("tv")
                query = query.filter(TRANSFERLEDGER.MEDIA_TYPE.in_(types))
            if season_episode:
                season_no, episode_no, episode_end = parse_season_episode(season_episode)
                if season_no is not None:
                    query = query.filter(TRANSFERLEDGER.SEASON_NUMBER == season_no)
                if episode_no is not None:
                    query = query.filter(TRANSFERLEDGER.EPISODE_NUMBER == episode_no)
                if episode_end is not None:
                    query = query.filter(TRANSFERLEDGER.EPISODE_END == episode_end)
            elif season:
                season_no = season_number(season)
                if season_no is not None:
                    query = query.filter(TRANSFERLEDGER.SEASON_NUMBER == season_no)
                else:
                    return []
            return query.all()

    def get_present_episode_rows(
        self,
        season_episode: object,
        *,
        identity_id: str | None = None,
        tmdbid: int | None = None,
    ) -> list[TRANSFERLEDGER]:
        """查询某集仍未删除的转移记录，供下载去重使用（数值季集比较）."""
        if not str(season_episode or "").strip():
            return []
        season_no, episode_no, episode_end = parse_season_episode(season_episode)
        with self.readonly() as db:
            query = db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN == "transfer",
                TRANSFERLEDGER.PURGED_AT.is_(None),
                TRANSFERLEDGER.DEST_FILENAME.isnot(None),
                TRANSFERLEDGER.DEST_FILENAME != "",
                TRANSFERLEDGER.USER_DELETED_DEST_AT.is_(None),
                or_(
                    TRANSFERLEDGER.DEST_STATE.is_(None),
                    TRANSFERLEDGER.DEST_STATE.notin_(("missing", "deleted")),
                ),
            )
            if season_no is not None:
                query = query.filter(TRANSFERLEDGER.SEASON_NUMBER == season_no)
            if episode_no is not None:
                query = query.filter(TRANSFERLEDGER.EPISODE_NUMBER == episode_no)
            if episode_end is not None:
                query = query.filter(TRANSFERLEDGER.EPISODE_END == episode_end)
            if identity_id:
                query = query.filter(TRANSFERLEDGER.IDENTITY_ID == str(identity_id))
            elif tmdbid:
                query = query.filter(TRANSFERLEDGER.TMDBID == int(tmdbid))
            else:
                return []
            return query.all()

    def get_ledger_present_episode_rows(
        self,
        season_episode: object,
        *,
        identity_id: str | None = None,
    ) -> list[TRANSFERLEDGER]:
        """从账本查询某集仍有效的物理放置，供搜索已下载使用."""
        if not identity_id:
            return []
        return self.get_present_episode_rows(season_episode, identity_id=identity_id)

    def get_contiguous_transferred_episode_by_tmdb(self, tmdbid: int | None, season: int | None, start: int = 1) -> int:
        """查询某剧集某季已成功转移的从 start 起连续最大集号."""
        if not tmdbid:
            return 0
        with self.readonly() as db:
            rows = (
                db.query(
                    TRANSFERLEDGER.SEASON_NUMBER,
                    TRANSFERLEDGER.EPISODE_NUMBER,
                    TRANSFERLEDGER.EPISODE_END,
                )
                .filter(
                    TRANSFERLEDGER.ORIGIN == "transfer",
                    TRANSFERLEDGER.TMDBID == int(tmdbid),
                    TRANSFERLEDGER.PURGED_AT.is_(None),
                    TRANSFERLEDGER.USER_DELETED_DEST_AT.is_(None),
                )
                .all()
            )
        numeric_rows = [(row_season, episode_no, episode_end) for row_season, episode_no, episode_end in rows]
        return contiguous_episode_numbers(numeric_rows, int(season or 1), start=int(start or 1))

    def get_ledger_episode_rows_by_ref(self, ref: str, season: int | None) -> list[TRANSFERLEDGER]:
        """账本优先的连续集数查询；只接受真实有效目标."""
        value = str(ref or "").strip()
        season_num = int(season or 1)
        if not value:
            return []
        with self.readonly() as db:
            query = db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN == "transfer",
                TRANSFERLEDGER.PURGED_AT.is_(None),
                TRANSFERLEDGER.SEASON_NUMBER == season_num,
                TRANSFERLEDGER.DEST_FILENAME.isnot(None),
                TRANSFERLEDGER.DEST_FILENAME != "",
                TRANSFERLEDGER.USER_DELETED_DEST_AT.is_(None),
                or_(
                    TRANSFERLEDGER.DEST_STATE.is_(None),
                    TRANSFERLEDGER.DEST_STATE.notin_(("missing", "deleted")),
                ),
            )
            if value.startswith("id:"):
                query = query.filter(TRANSFERLEDGER.IDENTITY_ID == value[3:])
            elif ":" in value:
                provider, external = value.split(":", 1)
                query = query.filter(
                    TRANSFERLEDGER.ANCHOR_PROVIDER == provider,
                    TRANSFERLEDGER.ANCHOR_EXTERNAL_ID == external,
                )
            else:
                return []
            return query.all()

    def get_contiguous_transferred_episode_by_ref(
        self,
        ref: str,
        season: int | None,
        media_type: str | None = None,
        start: int = 1,
    ) -> int:
        """按统一引用查询该季连续已转移集数."""
        if not str(ref or "").strip():
            return 0
        season_num = int(season or 1)
        ledger_rows = self.get_ledger_episode_rows_by_ref(ref, season_num)
        if ledger_rows:
            numeric_rows = [(row.SEASON_NUMBER, row.EPISODE_NUMBER, row.EPISODE_END) for row in ledger_rows]
            return contiguous_episode_numbers(numeric_rows, season_num, start=int(start or 1))
        rows = self.get_transfer_info_by_ref(ref, season=season_num, media_type=media_type) or []
        numeric_rows = [(row.SEASON_NUMBER, row.EPISODE_NUMBER, row.EPISODE_END) for row in rows]
        return contiguous_episode_numbers(numeric_rows, season_num, start=int(start or 1))

    # ==================== 删除 ====================

    def delete_transfer_history_by_source(self, source_path: str, source_filename: str) -> None:
        src_key = placement_keys(
            source_backend="local",
            source_path=source_path,
            source_filename=source_filename,
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN == "transfer",
                TRANSFERLEDGER.SOURCE_KEY == src_key,
            ).delete(synchronize_session=False)

    def is_transfer_history_exists_by_source_full_path(self, source_full_path: str) -> bool:
        """据源文件全路径查询识别转移记录."""
        src_key, _ = self._blacklist_key(source_full_path)
        with self.readonly() as db:
            return (
                db.query(TRANSFERLEDGER.ID)
                .filter(
                    TRANSFERLEDGER.ORIGIN.in_(BUSINESS_ORIGINS),
                    TRANSFERLEDGER.SOURCE_KEY == src_key,
                )
                .first()
                is not None
            )

    def get_transfer_history_by_source_full_path(self, source_full_path: str) -> TRANSFERLEDGER | None:
        """据源文件全路径取最近一条转移/同步记录."""
        source_full_path = normalize_path(source_full_path)
        src_key = placement_keys(
            source_backend="local",
            source_path=os.path.dirname(source_full_path),
            source_filename=os.path.basename(source_full_path),
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        with self.readonly() as db:
            return (
                db.query(TRANSFERLEDGER)
                .filter(
                    TRANSFERLEDGER.ORIGIN.in_(BUSINESS_ORIGINS),
                    TRANSFERLEDGER.SOURCE_KEY == src_key,
                )
                .order_by(TRANSFERLEDGER.LAST_AT.desc(), TRANSFERLEDGER.ID.desc())
                .first()
            )

    def get_transfer_history_by_source_dir(self, source_dir: str) -> list[TRANSFERLEDGER]:
        """据源目录取该目录及其子目录下所有转移/同步记录."""
        if not source_dir:
            return []
        norm = normalize_path(source_dir)
        prefix = norm.rstrip("/\\") + os.sep
        with self.readonly() as db:
            return (
                db.query(TRANSFERLEDGER)
                .filter(
                    TRANSFERLEDGER.ORIGIN.in_(BUSINESS_ORIGINS),
                    or_(
                        TRANSFERLEDGER.SOURCE_PATH == norm,
                        TRANSFERLEDGER.SOURCE_PATH.startswith(prefix, autoescape=True),
                    ),
                )
                .order_by(TRANSFERLEDGER.LAST_AT.desc(), TRANSFERLEDGER.ID.desc())
                .all()
            )

    def delete_transfer_log_by_id(self, logid: int) -> None:
        """删除识别记录（账本语义为隐藏，保留去重与事件）."""
        ledger_id = decode_ledger_id(logid)
        if ledger_id is None:
            return
        self.purge_ledger_by_id(ledger_id, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()))

    def delete_transfer_logs(self, logids: list[int]) -> None:
        """批量删除识别记录."""
        for logid in logids or []:
            self.delete_transfer_log_by_id(int(logid))

    def delete_transfer(self) -> None:
        """删除所有识别记录（物理删除，仅兼容旧调用）."""
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ORIGIN == "transfer").delete(synchronize_session=False)

    # ==================== 统计 ====================

    def get_transfer_statistics(self, days: int = 30, include_sync: bool = False) -> list:
        """查询历史记录统计（账本口径）."""
        return self.get_ledger_statistics(days, include_sync=include_sync)

    def get_transfer_series_statistics(self, days: int = 30, media_type: str | None = None) -> list:
        """按天统计首次入库剧集数（账本口径）."""
        return self.get_ledger_series_statistics(days, media_type)

    def get_ledger_statistics(self, days: int = 30, include_sync: bool = False) -> list:
        """账本按天/类型统计."""
        with self.readonly() as db:
            date_str = func.substr(TRANSFERLEDGER.LAST_AT, 1, 10).label("date_str")
            query = db.query(TRANSFERLEDGER.MEDIA_TYPE, date_str, func.count("*"))
            origins = BUSINESS_ORIGINS if include_sync else ("transfer",)
            query = query.filter(
                TRANSFERLEDGER.ORIGIN.in_(origins),
                TRANSFERLEDGER.PURGED_AT.is_(None),
            )
            if days > 0:
                begin_date = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
                query = query.filter(TRANSFERLEDGER.LAST_AT > begin_date)
            return query.group_by(TRANSFERLEDGER.MEDIA_TYPE, date_str).order_by(date_str).all()

    def get_ledger_series_statistics(self, days: int = 30, media_type: str | None = None) -> list:
        """账本按天统计首次入库剧数（按身份去重）."""
        with self.readonly() as db:
            media_type_value = media_type or ProviderMediaType.SERIES.value
            types = {media_type_value}
            if media_type_value == ProviderMediaType.SERIES.value:
                types.add("series")
            first_seen = db.query(
                TRANSFERLEDGER.IDENTITY_ID.label("identity_id"),
                func.min(func.substr(TRANSFERLEDGER.FIRST_AT, 1, 10)).label("date_str"),
            ).filter(
                TRANSFERLEDGER.ORIGIN == "transfer",
                TRANSFERLEDGER.PURGED_AT.is_(None),
                TRANSFERLEDGER.MEDIA_TYPE.in_(sorted(types)),
                TRANSFERLEDGER.IDENTITY_ID.isnot(None),
                TRANSFERLEDGER.IDENTITY_ID != "",
            )
            sub = first_seen.group_by(TRANSFERLEDGER.IDENTITY_ID).subquery()
            query = db.query(sub.c.date_str, func.count())
            if days > 0:
                begin_date = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
                query = query.filter(sub.c.date_str > begin_date)
            return query.group_by(sub.c.date_str).order_by(sub.c.date_str).all()

    # ==================== Transfer Unknown ====================

    def get_transfer_unknowns(self) -> list[TRANSFERUNKNOWN]:
        return self.get_transfer_unknown_paths()

    def get_transfer_unknown_paths(self) -> list[TRANSFERUNKNOWN]:
        """查询未识别的记录列表."""
        with self.session() as db:
            return db.query(TRANSFERUNKNOWN).filter(TRANSFERUNKNOWN.STATE == "N").all()

    def get_transfer_unknown_paths_by_page(
        self, search: str | None, page: int, rownum: int
    ) -> tuple[int, list[TRANSFERUNKNOWN]]:
        """按页查询未识别的记录列表."""
        begin_pos = 0 if int(page) == 1 else (int(page) - 1) * int(rownum)
        if search:
            search = f"%{search}%"
            with self.session() as db:
                count = (
                    db.query(TRANSFERUNKNOWN)
                    .filter((TRANSFERUNKNOWN.STATE == "N") & (TRANSFERUNKNOWN.PATH.like(search)))
                    .count()
                )
                data = (
                    db.query(TRANSFERUNKNOWN)
                    .filter((TRANSFERUNKNOWN.STATE == "N") & (TRANSFERUNKNOWN.PATH.like(search)))
                    .order_by(TRANSFERUNKNOWN.ID.desc())
                    .limit(int(rownum))
                    .offset(begin_pos)
                    .all()
                )
                return count, data
        with self.session() as db:
            return (
                db.query(TRANSFERUNKNOWN).filter(TRANSFERUNKNOWN.STATE == "N").count(),
                db.query(TRANSFERUNKNOWN)
                .filter(TRANSFERUNKNOWN.STATE == "N")
                .order_by(TRANSFERUNKNOWN.ID.desc())
                .limit(int(rownum))
                .offset(begin_pos)
                .all(),
            )

    def update_transfer_unknown_state(self, path: str) -> None:
        """更新未识别记录为识别."""
        if not path:
            return
        norm = normalize_path(path)
        with self.session() as db:
            db.query(TRANSFERUNKNOWN).filter(
                or_(TRANSFERUNKNOWN.PATH == norm, TRANSFERUNKNOWN.PATH.like(f"{norm}/%"))
            ).update({"STATE": "Y"})

    def delete_transfer_unknowns(self, tids: list[int]) -> None:
        """批量删除未识别记录."""
        if not tids:
            return
        with self.session() as db:
            db.query(TRANSFERUNKNOWN).filter(TRANSFERUNKNOWN.ID.in_(tids)).delete()

    def delete_transfer_unknown(self, tid: int | None) -> None:
        """删除未识别记录."""
        if not tid:
            return
        self.delete_transfer_unknowns([tid])

    def get_transfer_unknown_by_id(self, tid: int | None) -> TRANSFERUNKNOWN | None:
        return self.get_unknown_info_by_id(tid)

    def get_unknown_info_by_id(self, tid: int | None) -> TRANSFERUNKNOWN | None:
        """查询未识别记录."""
        if not tid:
            return None
        with self.session() as db:
            return db.query(TRANSFERUNKNOWN).filter(TRANSFERUNKNOWN.ID == int(tid)).first()

    def get_transfer_unknown_by_path(self, path: str) -> list[TRANSFERUNKNOWN]:
        """根据路径查询未识别记录."""
        if not path:
            return []
        with self.session() as db:
            return db.query(TRANSFERUNKNOWN).filter(TRANSFERUNKNOWN.PATH == normalize_path(path)).all()

    def is_exists_transfer_unknowns(self, path: str) -> bool:
        return self.is_transfer_unknown_exists(path)

    def is_transfer_unknown_exists(self, path: str) -> bool:
        """查询未识别记录是否存在."""
        if not path:
            return False
        with self.session() as db:
            return db.query(TRANSFERUNKNOWN).filter(TRANSFERUNKNOWN.PATH == normalize_path(path)).count() > 0

    def is_need_insert_transfer_unknown(self, path: str) -> bool:
        """检查是否需要插入未识别记录."""
        if not path:
            return False
        unknowns = self.get_transfer_unknown_by_path(path)
        if not unknowns:
            return True

        has_unprocessed = any(str(unknown.STATE or "") == "N" for unknown in unknowns)
        if has_unprocessed:
            return True

        if self.is_transfer_history_exists_by_source_full_path(path):
            return False

        tids = [int(str(unknown.ID)) for unknown in unknowns if unknown.ID is not None]
        if tids:
            self.delete_transfer_unknowns(tids)
        return True

    def insert_transfer_unknown(self, path: str, dest: str, rmt_mode: str) -> None:
        """插入未识别记录."""
        if not path:
            return
        if self.is_transfer_unknown_exists(path):
            return
        path = normalize_path(path)
        dest = normalize_path(dest) if dest else ""
        with self.session() as db:
            db.add(TRANSFERUNKNOWN(PATH=path, DEST=dest, STATE="N", MODE=rmt_mode or ""))

    def truncate_transfer_unknowns(self) -> None:
        with self.session() as db:
            db.query(TRANSFERUNKNOWN).delete()

    # ==================== 黑名单（账本 marker） ====================

    @staticmethod
    def _delete_blacklist_marker(db, path: str) -> None:
        if not path:
            return
        src_key = placement_keys(
            source_backend="local",
            source_path=os.path.dirname(normalize_path(path)),
            source_filename=os.path.basename(normalize_path(path)),
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        db.query(TRANSFERLEDGER).filter(
            TRANSFERLEDGER.ORIGIN == BLACKLIST_ORIGIN,
            TRANSFERLEDGER.SOURCE_KEY == src_key,
        ).delete(synchronize_session=False)

    def is_transfer_in_blacklist(self, path: str) -> bool:
        """查询是否已被标记处理（账本 marker）."""
        if not path:
            return False
        src_key, _ = self._blacklist_key(path)
        with self.readonly() as db:
            return (
                db.query(TRANSFERLEDGER.ID)
                .filter(
                    TRANSFERLEDGER.ORIGIN == BLACKLIST_ORIGIN,
                    TRANSFERLEDGER.SOURCE_KEY == src_key,
                )
                .first()
                is not None
            )

    def is_exists_transfer_blacklist(self, path: str) -> bool:
        return self.is_transfer_in_blacklist(path)

    def is_transfer_notin_blacklist(self, path: str) -> bool:
        """查询是否不在黑名单."""
        return not self.is_transfer_in_blacklist(path)

    def insert_transfer_blacklist(self, path: str) -> None:
        """把已处理路径写入账本 marker（幂等）."""
        if not path:
            return
        full = normalize_path(path)
        src_key, marker_key = self._blacklist_key(full)
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        try:
            with self.session() as db:
                row = db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.LEDGER_KEY == marker_key).first()
                if row is None:
                    kind = "dir" if not os.path.splitext(os.path.basename(full))[1] else "file"
                    db.add(
                        TRANSFERLEDGER(
                            LEDGER_KEY=marker_key,
                            SOURCE_KEY=src_key,
                            DEST_KEY=ledger_key(BLACKLIST_ORIGIN, src_key),
                            SOURCE_PATH=os.path.dirname(full),
                            SOURCE_FILENAME=os.path.basename(full),
                            SOURCE_BACKEND="local",
                            DEST_PATH="",
                            DEST_FILENAME="",
                            DEST_BACKEND="local",
                            ORIGIN=BLACKLIST_ORIGIN,
                            KIND=kind,
                            ROLE="primary",
                            SOURCE="",
                            CATEGORY="",
                            MEDIA_TYPE="",
                            TITLE="",
                            YEAR="",
                            TMDBID=0,
                            SOURCE_STATE="present",
                            DEST_STATE="unknown",
                            FIRST_AT=at,
                            LAST_AT=at,
                            PLACEMENT_COUNT=1,
                        )
                    )
                else:
                    row.LAST_AT = at
                    row.PLACEMENT_COUNT = int(row.PLACEMENT_COUNT or 0) + 1
        except IntegrityError:
            return

    def delete_transfer_blacklist(self, path: str) -> None:
        """删除单条转移去重 marker，不触及目录同步/转移账本."""
        with self.session() as db:
            self._delete_blacklist_marker(db, path)

    def truncate_transfer_blacklist(self) -> None:
        """清空转移黑名单 marker；保留目录同步与转移账本."""
        with self.session() as db:
            db.query(TRANSFERLEDGER).filter(TRANSFERLEDGER.ORIGIN == BLACKLIST_ORIGIN).delete(synchronize_session=False)

    # ==================== 目录同步账本 ====================

    def _sync_dest_full(self, path: str, src: str, dest: str) -> str:
        source_root = normalize_path(str(src))
        dest_root = normalize_path(dest)
        try:
            rel = os.path.relpath(normalize_path(path), source_root)
            return dest_root if rel == "." else normalize_path(os.path.join(dest_root, rel))
        except ValueError:
            return dest_root

    def is_sync_in_history(self, path: str, dest: str) -> bool:
        """账本是否已有该源路径的目录同步记录（目标不要求仍存在）."""
        if not path:
            return False
        full = normalize_path(path)
        src_key = placement_keys(
            source_backend="local",
            source_path=os.path.dirname(full),
            source_filename=os.path.basename(full),
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        dest_root = normalize_path(dest)
        with self.readonly() as db:
            rows = (
                db.query(TRANSFERLEDGER.DEST_PATH)
                .filter(
                    TRANSFERLEDGER.ORIGIN == "directory_sync",
                    TRANSFERLEDGER.SOURCE_KEY == src_key,
                )
                .all()
            )
        if not dest_root:
            return bool(rows)
        for (dest_path,) in rows:
            current = str(dest_path or "")
            if current == dest_root or current.startswith(dest_root.rstrip("/\\") + os.sep):
                return True
        return False

    def insert_sync_history(
        self,
        path: str,
        src: str,
        dest: str,
        src_backend: str = "local",
        dest_backend: str = "local",
    ) -> None:
        """写入目录同步账本与事件（目标完整路径）."""
        if not path or not dest:
            return
        full = normalize_path(path)
        dest_full = self._sync_dest_full(full, src, dest)
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        kind = "dir" if not os.path.splitext(os.path.basename(dest_full))[1] else "file"
        with self.session() as db:
            row, event_type = self._upsert_ledger(
                db,
                source_backend=src_backend,
                source_path=os.path.dirname(full),
                source_filename=os.path.basename(full),
                dest_backend=dest_backend,
                dest_path=os.path.dirname(dest_full),
                dest_filename=os.path.basename(dest_full),
                origin="directory_sync",
                at=at,
                source_display="目录同步",
                kind=kind,
            )
            self._append_event(db, row, event_type, at)

    def delete_sync_history(self, path: str, dest: str) -> None:
        """删除指定源的目录同步账本行（目标文件被删除后用于重新同步）."""
        if not path:
            return
        full = normalize_path(path)
        src_key = placement_keys(
            source_backend="local",
            source_path=os.path.dirname(full),
            source_filename=os.path.basename(full),
            dest_backend="local",
            dest_path="",
            dest_filename="",
        )[0]
        dest_root = normalize_path(dest)
        with self.session() as db:
            query = db.query(TRANSFERLEDGER).filter(
                TRANSFERLEDGER.ORIGIN == "directory_sync",
                TRANSFERLEDGER.SOURCE_KEY == src_key,
            )
            rows = query.all()
            for row in rows:
                current = str(row.DEST_PATH or "")
                if not dest_root or current == dest_root or current.startswith(dest_root.rstrip("/\\") + os.sep):
                    db.delete(row)
