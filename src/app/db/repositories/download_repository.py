"""
Download Repository
Handles download history, settings and indexer statistics related database operations.
"""

import os.path
import time
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Integer, and_, case, cast, func, or_, tuple_

from app.db.models import DOWNLOADHISTORY, DOWNLOADSETTING, INDEXERSTATISTICS
from app.db.repositories.base_repository import BaseRepository
from app.db.repositories.episode_progress import contiguous_episode_numbers
from app.db.repositories.identity_resolver import IdentityResolver
from app.domain.episode_utils import infer_episode_key
from app.domain.media_ref import is_tmdb_media
from app.domain.season import (
    episode_number,
    episode_range,
    parse_season_episode,
    season_episode_label,
    season_key,
    season_number,
)


def _media_season_numbers(media_info: Any, se_text: object) -> tuple[int | None, int | None, int | None]:
    """从已格式化的季集文本/媒体数值字段推导 (季, 集, 结束集)."""
    season_no, episode_no, episode_end = parse_season_episode(se_text)
    if season_no is None:
        season_no = season_number(getattr(media_info, "begin_season", None))
    if episode_no is None:
        episode_no = episode_number(getattr(media_info, "begin_episode", None))
    if episode_end is None:
        episode_end = episode_number(getattr(media_info, "end_episode", None))
    if episode_end is None and episode_no is not None:
        episode_end = episode_no
    return season_no, episode_no, episode_end


def _apply_episode_scope(query, value: object):
    """按季集文本追加数值过滤；数值列为空的旧数据回落显示列匹配."""
    season_no, episode_no, episode_end = parse_season_episode(value)
    text = str(value or "").strip()
    if season_no is None and episode_no is None:
        return query.filter(DOWNLOADHISTORY.SE == text) if text else query
    numeric = [DOWNLOADHISTORY.SEASON_NUMBER == season_no]
    if episode_no is not None:
        numeric.append(DOWNLOADHISTORY.EPISODE_NUMBER == episode_no)
    if episode_end is not None:
        numeric.append(DOWNLOADHISTORY.EPISODE_END == episode_end)
    legacy = and_(
        DOWNLOADHISTORY.SEASON_NUMBER.is_(None),
        DOWNLOADHISTORY.SE == (season_episode_label(season_no, episode_no, episode_end) or text),
    )
    return query.filter(or_(and_(*numeric), legacy))


def _apply_season_scope(query, value: object):
    """按季号追加数值过滤；数值列为空的旧数据回落显示列前缀."""
    season_no = season_number(value)
    if season_no is None:
        text = str(value or "").strip()
        return query.filter(DOWNLOADHISTORY.SE.like(f"{text}%")) if text else query
    legacy_prefix = season_key(season_no)
    return query.filter(
        or_(
            DOWNLOADHISTORY.SEASON_NUMBER == season_no,
            and_(
                DOWNLOADHISTORY.SEASON_NUMBER.is_(None),
                DOWNLOADHISTORY.SE.like(f"{legacy_prefix}%"),
            ),
        )
    )


class DownloadRepository(BaseRepository):
    """
    下载历史和设置仓储
    处理下载历史、下载设置和索引器统计的数据库操作
    """

    def _identity_for_media(self, media_info: Any) -> str:
        return IdentityResolver().resolve_media(media_info, allow_local=True).identity_id

    # ==================== Download History ====================

    def is_exists_download_history(self, enclosure: str | None, downloader: str, download_id: str) -> bool:
        """
        查询下载历史是否存在，按 downloader + download_id 唯一键判断。
        """
        with self.session() as db:
            return (
                db.query(DOWNLOADHISTORY.ID)
                .filter(DOWNLOADHISTORY.DOWNLOADER == downloader, DOWNLOADHISTORY.DOWNLOAD_ID == download_id)
                .first()
                is not None
            )

    def is_exists_download_history_by_tmdb(self, tmdb_id: int | None, season_episode: str | None) -> bool:
        """
        查询下载历史是否存在，根据TMDB ID和季集信息
        """
        if not tmdb_id:
            return False

        with self.session() as db:
            query = db.query(DOWNLOADHISTORY.ID).filter(
                DOWNLOADHISTORY.TMDBID != "", cast(DOWNLOADHISTORY.TMDBID, Integer) == tmdb_id
            )

            if season_episode:
                query = _apply_episode_scope(query, season_episode)

            return query.first() is not None

    def is_completed_download_history_by_tmdb(self, tmdb_id: int | str | None, season_episode: str | None) -> bool:
        """
        查询已完成的下载历史是否存在，根据TMDB ID和季集信息（仅匹配 STATE=completed）
        """
        if not tmdb_id:
            return False

        with self.session() as db:
            query = db.query(DOWNLOADHISTORY.ID).filter(
                DOWNLOADHISTORY.TMDBID != "",
                DOWNLOADHISTORY.STATE == "completed",
                cast(DOWNLOADHISTORY.TMDBID, Integer) == int(tmdb_id),
            )

            if season_episode:
                query = _apply_episode_scope(query, season_episode)
            return query.first() is not None

    def is_completed_download_history_by_identity(
        self,
        *,
        identity_id: str | None,
        anchor_provider: str | None,
        anchor_external_id: str | None,
        season_episode: str | None,
    ) -> bool:
        """按统一身份查询已完成下载（不依赖 TMDB 数字 ID）."""
        if not identity_id and not (anchor_provider and anchor_external_id):
            return False
        with self.session() as db:
            query = db.query(DOWNLOADHISTORY.ID).filter(DOWNLOADHISTORY.STATE == "completed")
            if identity_id:
                query = query.filter(DOWNLOADHISTORY.IDENTITY_ID == str(identity_id))
            else:
                query = query.filter(
                    DOWNLOADHISTORY.ANCHOR_PROVIDER == str(anchor_provider),
                    DOWNLOADHISTORY.ANCHOR_EXTERNAL_ID == str(anchor_external_id),
                )
            if season_episode:
                query = _apply_episode_scope(query, season_episode)
            return query.first() is not None

    def is_completed_download_history_by_series(self, series_key: str | None, season_episode: str | None) -> bool:
        """按内部 series_key + 季集查询已完成下载，跨来源共享."""
        if not series_key:
            return False
        with self.session() as db:
            query = db.query(DOWNLOADHISTORY.ID).filter(
                DOWNLOADHISTORY.SERIES_KEY == str(series_key),
                DOWNLOADHISTORY.STATE == "completed",
            )
            if season_episode:
                query = _apply_episode_scope(query, season_episode)
            return query.first() is not None

    def get_contiguous_completed_episode_by_tmdb(
        self, tmdb_id: int | str | None, season: int | None, start: int = 1
    ) -> int:
        """
        查询某剧集某季已完成的下载历史中「从订阅起点 start 起连续」的最大集号（重订阅续订用）。
        解析逻辑见 episode_progress.contiguous_episodes。
        """
        if not tmdb_id:
            return 0
        with self.session() as db:
            rows = (
                db.query(
                    DOWNLOADHISTORY.SEASON_NUMBER,
                    DOWNLOADHISTORY.EPISODE_NUMBER,
                    DOWNLOADHISTORY.EPISODE_END,
                    DOWNLOADHISTORY.SE,
                )
                .filter(
                    DOWNLOADHISTORY.TMDBID != "",
                    DOWNLOADHISTORY.STATE == "completed",
                    DOWNLOADHISTORY.TMDBID == str(tmdb_id),
                )
                .all()
            )
        numeric_rows = []
        for row_season, episode_no, episode_end, display in rows:
            if row_season is None and episode_no is None and display:
                row_season, episode_no, episode_end = parse_season_episode(display)
            numeric_rows.append((row_season, episode_no, episode_end))
        return contiguous_episode_numbers(numeric_rows, int(season or 1), start=int(start or 1))

    def get_contiguous_completed_episode_by_ref(
        self,
        *,
        identity_id: str | None,
        anchor_provider: str | None,
        anchor_external_id: str | None,
        season: int | None,
        start: int = 1,
    ) -> int:
        """按多元身份查询已完成下载的连续集数（非 TMDB 订阅续订用）."""
        if not identity_id and not (anchor_provider and anchor_external_id):
            return 0
        with self.session() as db:
            query = db.query(
                DOWNLOADHISTORY.SEASON_NUMBER,
                DOWNLOADHISTORY.EPISODE_NUMBER,
                DOWNLOADHISTORY.EPISODE_END,
                DOWNLOADHISTORY.SE,
            ).filter(DOWNLOADHISTORY.STATE == "completed")
            if identity_id:
                query = query.filter(DOWNLOADHISTORY.IDENTITY_ID == str(identity_id))
            else:
                query = query.filter(
                    DOWNLOADHISTORY.ANCHOR_PROVIDER == str(anchor_provider),
                    DOWNLOADHISTORY.ANCHOR_EXTERNAL_ID == str(anchor_external_id),
                )
            rows = query.all()
        numeric_rows = []
        for row_season, episode_no, episode_end, display in rows:
            if row_season is None and episode_no is None and display:
                row_season, episode_no, episode_end = parse_season_episode(display)
            numeric_rows.append((row_season, episode_no, episode_end))
        return contiguous_episode_numbers(numeric_rows, int(season or 1), start=int(start or 1))

    def delete_download_history_by_tmdb(self, tmdb_id: int | str | None, season_prefix: str | None = None) -> int:
        """
        删除已完成的下载历史，根据TMDB ID和可选的季前缀（仅删除 STATE=completed，保留下载中的）
        """
        if not tmdb_id:
            return 0

        with self.session() as db:
            query = db.query(DOWNLOADHISTORY).filter(
                DOWNLOADHISTORY.TMDBID != "",
                DOWNLOADHISTORY.STATE == "completed",
                cast(DOWNLOADHISTORY.TMDBID, Integer) == int(tmdb_id),
            )

            if season_prefix:
                query = _apply_season_scope(query, season_prefix)

            count = query.count()
            query.delete(synchronize_session="fetch")
            db.commit()
            return count

    def delete_download_history_by_identity(
        self,
        *,
        identity_id: str | None,
        anchor_provider: str | None,
        anchor_external_id: str | None,
        season_prefix: str | None = None,
    ) -> int:
        """按多元身份删除已完成下载历史（洗版重下用）."""
        identity_id = str(identity_id or "").strip()
        anchor_provider = str(anchor_provider or "").strip()
        anchor_external_id = str(anchor_external_id or "").strip()
        if not identity_id and not (anchor_provider and anchor_external_id):
            return 0
        with self.session() as db:
            query = db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.STATE == "completed")
            if identity_id:
                query = query.filter(DOWNLOADHISTORY.IDENTITY_ID == identity_id)
            else:
                query = query.filter(
                    DOWNLOADHISTORY.ANCHOR_PROVIDER == anchor_provider,
                    DOWNLOADHISTORY.ANCHOR_EXTERNAL_ID == anchor_external_id,
                )
            if season_prefix:
                query = _apply_season_scope(query, season_prefix)
            count = query.count()
            query.delete(synchronize_session="fetch")
            db.commit()
            return count

    def delete_download_history_by_id(self, hid: int | str | None, user=None) -> bool:
        """按历史记录 ID 删除单条下载历史（非超管仅可删除本人或系统记录）."""
        if not hid:
            return False
        with self.session() as db:
            query = db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.ID == int(hid))
            if user is not None and not user.is_superadmin:
                query = query.filter(or_(DOWNLOADHISTORY.USER_ID == user.user_id, DOWNLOADHISTORY.USER_ID.is_(None)))
            count = query.delete(synchronize_session="fetch")
            db.commit()
            return count > 0

    def delete_all_download_history(self, user=None) -> int:
        """删除全部下载历史（非超管仅删除本人或系统记录），返回删除条数."""
        with self.session() as db:
            query = db.query(DOWNLOADHISTORY)
            if user is not None and not user.is_superadmin:
                query = query.filter(or_(DOWNLOADHISTORY.USER_ID == user.user_id, DOWNLOADHISTORY.USER_ID.is_(None)))
            count = query.delete(synchronize_session="fetch")
            db.commit()
            return int(count or 0)

    def insert_download_history(
        self,
        media_info: Any,
        downloader: str,
        download_id: str,
        save_dir: str,
        user_id: int | None = None,
        state: str = "downloading",
    ) -> int | None:
        """
        新增下载历史（user_id 为发起人；None 为订阅/系统触发的全局下载）
        """
        if not media_info:
            return
        # title 为空时，用 org_string 或 get_name() 回退，确保能写入历史
        title = media_info.title or media_info.get_name() or media_info.org_string
        if not title:
            return
        # 回填到 media_info，确保后续使用一致
        media_info.title = title

        # 截断超长 ENCLOSURE：去掉磁力链接中多余的 tracker，只保留核心 btih
        enclosure = media_info.enclosure
        if enclosure and enclosure.startswith("magnet:"):
            # 只保留 magnet:?xt=urn:btih:HASH 部分，去掉 &tr= tracker 列表
            core = enclosure.split("&")[0]
            enclosure = core
        elif enclosure and len(enclosure) > 4000:
            enclosure = enclosure[:4000]
        media_info.enclosure = enclosure
        series_key = getattr(media_info, "series_key", None)
        update_se = media_info.get_season_episode_string() or ""
        insert_se = infer_episode_key(update_se, media_info.org_string or media_info.title or "")
        update_numbers = _media_season_numbers(media_info, update_se)
        insert_numbers = _media_season_numbers(media_info, insert_se)

        with self.session() as db:
            if self.is_exists_download_history(enclosure=enclosure, downloader=downloader, download_id=download_id):
                db.query(DOWNLOADHISTORY).filter(
                    DOWNLOADHISTORY.DOWNLOADER == downloader,
                    DOWNLOADHISTORY.DOWNLOAD_ID == download_id,
                ).update(
                    {
                        "TITLE": media_info.title,
                        "YEAR": media_info.year or "",
                        "TYPE": media_info.type.value if media_info.type else "",
                        "TMDBID": (media_info.tmdb_id or "") if is_tmdb_media(media_info) else "",
                        "VOTE": media_info.vote_average or "",
                        "POSTER": media_info.get_poster_image() or "",
                        "OVERVIEW": media_info.overview or "",
                        "TORRENT": media_info.org_string,
                        "ENCLOSURE": media_info.enclosure or "",
                        "DESC": media_info.description or "",
                        "SITE": media_info.site or "",
                        "DOWNLOADER": downloader,
                        "DOWNLOAD_ID": download_id,
                        "SAVE_PATH": save_dir,
                        "SE": update_se,
                        "SEASON_NUMBER": update_numbers[0],
                        "EPISODE_NUMBER": update_numbers[1],
                        "EPISODE_END": update_numbers[2],
                        "STATE": state,
                        "DATE": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
                        "IDENTITY_ID": self._identity_for_media(media_info),
                        "SERIES_KEY": series_key,
                        "ANCHOR_PROVIDER": getattr(media_info, "anchor_provider", None),
                        "ANCHOR_EXTERNAL_ID": getattr(media_info, "anchor_external_id", None),
                        "CONTENT_PROFILE": getattr(media_info, "content_profile", None),
                        **({"USER_ID": user_id} if user_id is not None else {}),
                    }
                )
            else:
                db.add(
                    DOWNLOADHISTORY(
                        USER_ID=user_id,
                        TITLE=media_info.title,
                        YEAR=media_info.year or "",
                        TYPE=media_info.type.value if media_info.type else "",
                        TMDBID=(media_info.tmdb_id or "") if is_tmdb_media(media_info) else "",
                        VOTE=media_info.vote_average or "",
                        POSTER=media_info.get_poster_image() or "",
                        OVERVIEW=media_info.overview or "",
                        TORRENT=media_info.org_string,
                        ENCLOSURE=media_info.enclosure or "",
                        DESC=media_info.description or "",
                        DATE=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
                        SITE=media_info.site or "",
                        DOWNLOADER=downloader,
                        DOWNLOAD_ID=download_id,
                        SAVE_PATH=save_dir,
                        SE=insert_se,
                        SEASON_NUMBER=insert_numbers[0],
                        EPISODE_NUMBER=insert_numbers[1],
                        EPISODE_END=insert_numbers[2],
                        STATE=state,
                        IDENTITY_ID=self._identity_for_media(media_info),
                        SERIES_KEY=series_key,
                        ANCHOR_PROVIDER=getattr(media_info, "anchor_provider", None),
                        ANCHOR_EXTERNAL_ID=getattr(media_info, "anchor_external_id", None),
                        CONTENT_PROFILE=getattr(media_info, "content_profile", None),
                    )
                )
            db.flush()
            row = (
                db.query(DOWNLOADHISTORY)
                .filter(DOWNLOADHISTORY.DOWNLOADER == downloader, DOWNLOADHISTORY.DOWNLOAD_ID == download_id)
                .order_by(DOWNLOADHISTORY.ID.desc())
                .first()
            )
            return row.ID if row is not None else None

    def get_download_history_by_download_id(self, downloader: str, download_id: str):
        """按下载器任务 ID 查询下载历史（生命周期 completed 事件回落用）."""
        with self.session() as db:
            return (
                db.query(DOWNLOADHISTORY)
                .filter(
                    DOWNLOADHISTORY.DOWNLOADER == downloader,
                    DOWNLOADHISTORY.DOWNLOAD_ID == download_id,
                )
                .order_by(DOWNLOADHISTORY.ID.desc())
                .first()
            )

    def get_download_history(
        self,
        date: str | None = None,
        hid: int | None = None,
        num: int = 30,
        page: int = 1,
        user=None,
        keyword: str | None = None,
    ) -> list[DOWNLOADHISTORY]:
        """
        查询下载历史
        修复：使用标准 GROUP BY 语法兼容 MySQL/PostgreSQL
        """
        with self.session() as db:
            if hid:
                query = db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.ID == int(hid))
                if user is not None and not user.is_superadmin:
                    query = query.filter(
                        or_(DOWNLOADHISTORY.USER_ID == user.user_id, DOWNLOADHISTORY.USER_ID.is_(None))
                    )
                return query.all()

            # 按统一身份去重；非 TMDB 记录不再因为 TMDBID 为空而互相合并。
            group_key = case(
                (
                    and_(
                        DOWNLOADHISTORY.IDENTITY_ID.isnot(None),
                        DOWNLOADHISTORY.IDENTITY_ID != "",
                    ),
                    func.concat(
                        "identity:",
                        DOWNLOADHISTORY.IDENTITY_ID,
                        "|",
                        func.coalesce(DOWNLOADHISTORY.SE, ""),
                    ),
                ),
                (
                    and_(
                        DOWNLOADHISTORY.TMDBID.isnot(None),
                        DOWNLOADHISTORY.TMDBID != "",
                    ),
                    func.concat(
                        "tmdb:",
                        DOWNLOADHISTORY.TMDBID,
                        "|",
                        func.coalesce(DOWNLOADHISTORY.SE, ""),
                    ),
                ),
                (
                    and_(
                        DOWNLOADHISTORY.ANCHOR_PROVIDER.isnot(None),
                        DOWNLOADHISTORY.ANCHOR_PROVIDER != "",
                    ),
                    func.concat(
                        "anchor:",
                        DOWNLOADHISTORY.ANCHOR_PROVIDER,
                        ":",
                        func.coalesce(DOWNLOADHISTORY.ANCHOR_EXTERNAL_ID, ""),
                        "|",
                        func.coalesce(DOWNLOADHISTORY.SE, ""),
                    ),
                ),
                else_=func.concat("download:", DOWNLOADHISTORY.ID),
            )
            keyword_filter = None
            if keyword and str(keyword).strip():
                pattern = f"%{str(keyword).strip()}%"
                keyword_filter = or_(
                    DOWNLOADHISTORY.TITLE.ilike(pattern),
                    DOWNLOADHISTORY.SITE.ilike(pattern),
                    DOWNLOADHISTORY.SE.ilike(pattern),
                )
            sub_query_obj = db.query(
                group_key.label("group_key"),
                func.max(DOWNLOADHISTORY.DATE).label("max_date"),
            )
            if keyword_filter is not None:
                sub_query_obj = sub_query_obj.filter(keyword_filter)
            sub_query = sub_query_obj.group_by(group_key).subquery()

            owner_filter = None
            if user is not None and not user.is_superadmin:
                owner_filter = or_(DOWNLOADHISTORY.USER_ID == user.user_id, DOWNLOADHISTORY.USER_ID.is_(None))

            if date:
                base = db.query(DOWNLOADHISTORY).filter(date < DOWNLOADHISTORY.DATE)
                if owner_filter is not None:
                    base = base.filter(owner_filter)
                if keyword_filter is not None:
                    base = base.filter(keyword_filter)
                return (
                    base.join(
                        sub_query,
                        and_(
                            sub_query.c.group_key == group_key,
                            sub_query.c.max_date == DOWNLOADHISTORY.DATE,
                        ),
                    )
                    .order_by(DOWNLOADHISTORY.DATE.desc(), DOWNLOADHISTORY.ID.desc())
                    .all()
                )
            else:
                offset = (int(page) - 1) * int(num)
                base = db.query(DOWNLOADHISTORY)
                if owner_filter is not None:
                    base = base.filter(owner_filter)
                if keyword_filter is not None:
                    base = base.filter(keyword_filter)
                return (
                    base.join(
                        sub_query,
                        and_(
                            sub_query.c.group_key == group_key,
                            sub_query.c.max_date == DOWNLOADHISTORY.DATE,
                        ),
                    )
                    .order_by(DOWNLOADHISTORY.DATE.desc(), DOWNLOADHISTORY.ID.desc())
                    .limit(num)
                    .offset(offset)
                    .all()
                )

    def get_download_history_by_title(self, title: str) -> list[DOWNLOADHISTORY]:
        with self.session() as db:
            return db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.TITLE == title).all()

    def get_download_history_by_tmdb(self, tmdb_id: int | str | None) -> list[DOWNLOADHISTORY]:
        """按 TMDB 查询下载历史（待转移超时判断用，避免标题不一致导致漏判）。"""
        if not tmdb_id:
            return []
        with self.session() as db:
            return db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.TMDBID == str(tmdb_id)).all()

    def get_download_history_by_identity(
        self,
        *,
        identity_id: str | None = None,
        anchor_provider: str | None = None,
        anchor_external_id: str | None = None,
    ) -> list[DOWNLOADHISTORY]:
        """按统一身份/锚点查询下载历史（无 TMDB 的插件画像订阅超时判断用）."""
        conditions = []
        if identity_id:
            conditions.append(DOWNLOADHISTORY.IDENTITY_ID == str(identity_id))
        if anchor_provider and anchor_external_id:
            conditions.append(
                and_(
                    DOWNLOADHISTORY.ANCHOR_PROVIDER == str(anchor_provider),
                    DOWNLOADHISTORY.ANCHOR_EXTERNAL_ID == str(anchor_external_id),
                )
            )
        if not conditions:
            return []
        with self.session() as db:
            return db.query(DOWNLOADHISTORY).filter(or_(*conditions)).all()

    def get_download_history_by_path(self, path: str) -> DOWNLOADHISTORY | None:
        with self.session() as db:
            return (
                db.query(DOWNLOADHISTORY)
                .filter(DOWNLOADHISTORY.SAVE_PATH == os.path.normpath(path))
                .order_by(DOWNLOADHISTORY.DATE.desc())
                .first()
            )

    def get_download_history_list_by_path(self, path: str) -> list[DOWNLOADHISTORY]:
        """按路径返回全部下载记录（聚合目录多条）."""
        with self.session() as db:
            return (
                db.query(DOWNLOADHISTORY)
                .filter(DOWNLOADHISTORY.SAVE_PATH == os.path.normpath(path))
                .order_by(DOWNLOADHISTORY.DATE.desc())
                .all()
            )

    def count_download_history_by_path(self, path: str) -> int:
        with self.session() as db:
            return db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.SAVE_PATH == os.path.normpath(path)).count()

    def get_download_history_by_row_id(self, history_id: int) -> DOWNLOADHISTORY | None:
        """按历史记录主键查询（队列占位/重试对账用）."""
        with self.session() as db:
            return db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.ID == int(history_id)).first()

    def update_download_history_se(self, download_id: str, media_info: Any) -> bool:
        """整季包解析出实际集号后，回填下载历史的季集显示."""
        if not download_id or media_info is None:
            return False
        with self.session() as db:
            row = db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.DOWNLOAD_ID == str(download_id)).first()
            if row is None:
                return False
            se_text = media_info.get_season_episode_string() or row.SE
            row.SE = se_text
            row.SEASON_NUMBER, row.EPISODE_NUMBER, row.EPISODE_END = _media_season_numbers(media_info, se_text)
            row.TYPE = media_info.type.value if media_info.type else row.TYPE
            db.commit()
            return True

    def update_download_history_task(
        self,
        history_id: int,
        download_id: str,
        save_dir: str,
        state: str = "downloading",
        media_info: Any | None = None,
    ) -> bool:
        """队列任务添加成功后，用真实下载器任务 ID 更新占位历史."""
        with self.session() as db:
            row = db.query(DOWNLOADHISTORY).filter(DOWNLOADHISTORY.ID == int(history_id)).first()
            if row is None:
                return False
            row.DOWNLOAD_ID = download_id
            row.SAVE_PATH = save_dir
            row.STATE = state
            row.DATE = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
            if media_info is not None:
                row.TITLE = media_info.title or media_info.get_name() or row.TITLE
                row.YEAR = media_info.year or ""
                row.TYPE = media_info.type.value if media_info.type else ""
                row.TMDBID = (media_info.tmdb_id or "") if is_tmdb_media(media_info) else ""
                row.VOTE = media_info.vote_average or ""
                row.POSTER = media_info.get_poster_image() or ""
                row.OVERVIEW = media_info.overview or ""
                row.TORRENT = media_info.org_string
                row.ENCLOSURE = media_info.enclosure or ""
                row.DESC = media_info.description or ""
                row.SE = infer_episode_key(
                    media_info.get_season_episode_string() or "",
                    media_info.org_string or media_info.title or "",
                )
                row.SEASON_NUMBER, row.EPISODE_NUMBER, row.EPISODE_END = _media_season_numbers(media_info, row.SE)
                row.IDENTITY_ID = self._identity_for_media(media_info)
                row.ANCHOR_PROVIDER = getattr(media_info, "anchor_provider", None)
                row.ANCHOR_EXTERNAL_ID = getattr(media_info, "anchor_external_id", None)
                row.CONTENT_PROFILE = getattr(media_info, "content_profile", None)
            db.commit()
            return True

    def has_active_download_for_media(
        self,
        *,
        identity_id: str | None = None,
        anchor_provider: str | None = None,
        anchor_external_id: str | None = None,
        tmdb_id: str | int | None = None,
        series_key: str | None = None,
        season_episode: str | None = None,
    ) -> bool:
        """订阅再次搜索前检查同一媒体/分集是否已有在途下载."""
        states = (
            "pending",
            "queued",
            "downloading",
            "paused",
            "retrying",
            "blocked",
            "running",
        )
        conditions = []
        if identity_id:
            conditions.append(DOWNLOADHISTORY.IDENTITY_ID == str(identity_id))
        if anchor_provider and anchor_external_id:
            conditions.append(
                and_(
                    DOWNLOADHISTORY.ANCHOR_PROVIDER == str(anchor_provider),
                    DOWNLOADHISTORY.ANCHOR_EXTERNAL_ID == str(anchor_external_id),
                )
            )
        if str(tmdb_id or "").strip().isdigit():
            conditions.append(DOWNLOADHISTORY.TMDBID == str(tmdb_id))
        if series_key:
            conditions.append(DOWNLOADHISTORY.SERIES_KEY == str(series_key))
        if not conditions:
            return False
        with self.readonly() as db:
            rows = (
                db.query(
                    DOWNLOADHISTORY.SEASON_NUMBER,
                    DOWNLOADHISTORY.EPISODE_NUMBER,
                    DOWNLOADHISTORY.EPISODE_END,
                    DOWNLOADHISTORY.SE,
                )
                .filter(
                    DOWNLOADHISTORY.STATE.in_(states),
                    or_(*conditions),
                )
                .all()
            )
        if not rows:
            return False
        target = str(season_episode or "").strip()
        if not target:
            return True
        target_season = season_number(target)
        target_start, target_end = episode_range(target)
        target_episodes = (
            set(range(target_start, (target_end or target_start) + 1)) if target_start is not None else set()
        )
        if target_season is None and not target_episodes:
            return any(str(display or "").strip() == target for _, _, _, display in rows)
        for row_season, episode_no, episode_end, display in rows:
            if row_season is None and episode_no is None:
                if not str(display or "").strip():
                    return True
                row_season, episode_no, episode_end = parse_season_episode(display)
            if target_season is not None and row_season is not None and row_season != target_season:
                continue
            if not target_episodes:
                # 目标只到季（季包）：同季已有任意下载即视为重复
                return True
            if episode_no is None:
                # 在途下载是季包，保守视为覆盖目标集
                return True
            if target_start is None:
                continue
            active_end = episode_end or episode_no
            if any(target_start <= episode <= active_end for episode in range(episode_no, active_end + 1)):
                return True
        return False

    def get_active_download_states(self, identity_ids: set[str]) -> dict[str, str]:
        """返回指定身份最新的活跃下载状态，用于生命周期心跳/防误判停滞."""
        ids = {str(item) for item in identity_ids if item and str(item) != "preview"}
        if not ids:
            return {}
        active_states = (
            "downloading",
            "stalledUP",
            "checkingUP",
            "forcedDL",
            "metaDL",
            "queued",
            "queuedDL",
        )
        result: dict[str, str] = {}
        with self.readonly() as db:
            rows = (
                db.query(DOWNLOADHISTORY.IDENTITY_ID, DOWNLOADHISTORY.STATE)
                .filter(
                    DOWNLOADHISTORY.IDENTITY_ID.in_(ids),
                    DOWNLOADHISTORY.STATE.in_(active_states),
                )
                .order_by(DOWNLOADHISTORY.ID.desc())
                .all()
            )
            for identity_id, state in rows:
                result.setdefault(str(identity_id), str(state or ""))
        return result

    def get_download_history_by_downloader(self, downloader: str, download_id: str) -> DOWNLOADHISTORY | None:
        """
        根据下载器查找下载历史
        """
        with self.session() as db:
            return (
                db.query(DOWNLOADHISTORY)
                .filter(DOWNLOADHISTORY.DOWNLOADER == downloader, DOWNLOADHISTORY.DOWNLOAD_ID == download_id)
                .order_by(DOWNLOADHISTORY.DATE.desc())
                .first()
            )

    def get_download_history_by_id(self, download_id: str) -> DOWNLOADHISTORY | None:
        """
        仅根据下载ID查找最新的下载历史记录
        """
        with self.session() as db:
            return (
                db.query(DOWNLOADHISTORY)
                .filter(DOWNLOADHISTORY.DOWNLOAD_ID == download_id)
                .order_by(DOWNLOADHISTORY.DATE.desc())
                .first()
            )

    def get_active_downloads(self, days: int = 30, limit: int = 500) -> list[DOWNLOADHISTORY]:
        """
        获取最近几天内的下载任务（包含 downloading 和 completed）。
        兼容迁移后 STATE 被设为 completed 但任务实际还在下载的情况，
        由上层根据下载器实时进度判断真实状态并回写。
        """
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        with self.session() as db:
            sub = (
                db.query(
                    DOWNLOADHISTORY.DOWNLOADER,
                    DOWNLOADHISTORY.DOWNLOAD_ID,
                    func.max(DOWNLOADHISTORY.ID).label("max_id"),
                )
                .filter(
                    DOWNLOADHISTORY.STATE.in_(["downloading", "completed"]),
                    DOWNLOADHISTORY.DATE >= cutoff,
                )
                .group_by(DOWNLOADHISTORY.DOWNLOADER, DOWNLOADHISTORY.DOWNLOAD_ID)
                .subquery()
            )
            return (
                db.query(DOWNLOADHISTORY)
                .join(sub, DOWNLOADHISTORY.ID == sub.c.max_id)
                .order_by(DOWNLOADHISTORY.DATE.desc())
                .limit(limit)
                .all()
            )

    def update_download_state(self, downloader: str, download_id: str, state: str) -> None:
        """
        更新下载任务状态
        """
        with self.session() as db:
            db.query(DOWNLOADHISTORY).filter(
                DOWNLOADHISTORY.DOWNLOADER == downloader,
                DOWNLOADHISTORY.DOWNLOAD_ID == download_id,
            ).update({"STATE": state})

    def batch_update_download_state(self, items: list[tuple[str, str, str]]) -> None:
        """
        批量更新下载任务状态
        :param items: [(downloader, download_id, state), ...]
        """
        if not items:
            return

        # 按 state 分组批量更新
        states_map: dict[str, list[tuple[str, str]]] = {}
        for downloader, download_id, state in items:
            states_map.setdefault(state, []).append((downloader, download_id))

        with self.session() as db:
            for state, id_pairs in states_map.items():
                db.query(DOWNLOADHISTORY).filter(
                    tuple_(DOWNLOADHISTORY.DOWNLOADER, DOWNLOADHISTORY.DOWNLOAD_ID).in_(id_pairs)
                ).update({"STATE": state}, synchronize_session=False)

    # ==================== Download Settings ====================

    def delete_download_setting(self, sid: int | None) -> None:
        """
        删除下载设置
        """
        if not sid:
            return
        with self.session() as db:
            db.query(DOWNLOADSETTING).filter(DOWNLOADSETTING.ID == int(sid)).delete()

    def get_download_setting(self, sid: int | None = None) -> list[DOWNLOADSETTING]:
        """
        查询下载设置
        """
        with self.session() as db:
            if sid:
                return db.query(DOWNLOADSETTING).filter(DOWNLOADSETTING.ID == int(sid)).all()
            return db.query(DOWNLOADSETTING).all()

    def update_download_setting(
        self,
        sid: int | None,
        name: str,
        category: str,
        tags: str,
        is_paused: int,
        upload_limit: float,
        download_limit: float,
        ratio_limit: float,
        seeding_time_limit: float,
        downloader: str,
    ) -> None:
        """
        设置下载设置
        """
        with self.session() as db:
            if sid:
                db.query(DOWNLOADSETTING).filter(DOWNLOADSETTING.ID == int(sid)).update(
                    {
                        "NAME": name,
                        "CATEGORY": category,
                        "TAGS": tags,
                        "IS_PAUSED": int(is_paused),
                        "UPLOAD_LIMIT": int(float(upload_limit or 0)),
                        "DOWNLOAD_LIMIT": int(float(download_limit or 0)),
                        "RATIO_LIMIT": int(round(float(ratio_limit or 0), 2) * 100),
                        "SEEDING_TIME_LIMIT": int(float(seeding_time_limit or 0)),
                        "DOWNLOADER": downloader,
                    }
                )
            else:
                db.add(
                    DOWNLOADSETTING(
                        NAME=name,
                        CATEGORY=category,
                        TAGS=tags,
                        IS_PAUSED=int(is_paused),
                        UPLOAD_LIMIT=int(float(upload_limit or 0)),
                        DOWNLOAD_LIMIT=int(float(download_limit or 0)),
                        RATIO_LIMIT=int(round(float(ratio_limit or 0), 2) * 100),
                        SEEDING_TIME_LIMIT=int(float(seeding_time_limit or 0)),
                        DOWNLOADER=downloader,
                        NOTE="",
                    )
                )

    # ==================== Indexer Statistics ====================

    def insert_indexer_statistics(self, indexer: str, itype: str, seconds: int, result: str) -> None:
        """
        插入索引器统计，同时清理7天前的旧记录
        """
        cutoff = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        with self.session() as db:
            db.add(
                INDEXERSTATISTICS(
                    INDEXER=indexer,
                    TYPE=itype,
                    SECONDS=seconds,
                    RESULT=result,
                    DATE=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time())),
                )
            )
            db.query(INDEXERSTATISTICS).filter(INDEXERSTATISTICS.DATE < cutoff).delete()

    def delete_all_indexer_statistics(self) -> None:
        """
        删除所有搜索的记录
        """
        with self.session() as db:
            db.query(INDEXERSTATISTICS).delete()

    def get_indexer_statistics(self, client_id: str, hours: int = 24) -> list:
        """
        查询索引器统计（默认最近24小时）
        """
        cutoff = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        with self.session() as db:
            return (
                db.query(
                    INDEXERSTATISTICS.INDEXER,
                    func.count(INDEXERSTATISTICS.ID).label("TOTAL"),
                    func.sum(case((INDEXERSTATISTICS.RESULT == "N", 1), else_=0)).label("FAIL"),
                    func.sum(case((INDEXERSTATISTICS.RESULT == "Y", 1), else_=0)).label("SUCCESS"),
                    func.avg(INDEXERSTATISTICS.SECONDS).label("AVG"),
                )
                .filter(INDEXERSTATISTICS.TYPE == client_id, INDEXERSTATISTICS.DATE >= cutoff)
                .group_by(INDEXERSTATISTICS.INDEXER)
                .all()
            )
