"""
RSS领域 Repository 适配器
将旧版 SubscribeRepository 适配为新领域接口
"""

import hashlib
from functools import wraps

from app.db.repositories.subscribe_repository import SubscribeRepository
from app.domain.entities.rss import (
    SubscribeHistoryEntity,
    SubscribeMovieEntity,
    SubscribeState,
    SubscribeTvEntity,
)
from app.domain.media_types import ProviderMediaType
from app.infrastructure.distributed_lock.lock_manager import get_lock_manager
from app.schemas.auth import UserContext


def _subscribe_dedup_key(kind: str, media_info, kwargs: dict) -> str:
    """与查重条件一致的锁键：锚点优先，否则名称/年份/季."""
    anchor_provider = kwargs.get("anchor_provider")
    anchor_external_id = kwargs.get("anchor_external_id")
    user_id = kwargs.get("user_id")
    if anchor_provider and anchor_external_id:
        base = f"anchor:{anchor_provider}:{anchor_external_id}:{kwargs.get('content_profile') or ''}"
    else:
        year = getattr(media_info, "year", None)
        if kind == "tv":
            season = media_info.get_season_string() if hasattr(media_info, "get_season_string") else ""
            base = f"name:{getattr(media_info, 'title', '')}|year:{year}|season:{season}"
        else:
            base = f"name:{getattr(media_info, 'title', '')}|year:{year}"
    digest = hashlib.md5(base.encode()).hexdigest()
    return f"subscribe:add:{kind}:{user_id if user_id is not None else 'sys'}:{digest}"


def _serialize_subscribe_insert(kind: str):
    """同一查重键的订阅新增串行化，避免非锚点订阅并发插入重复行."""

    def decorator(fn):
        @wraps(fn)
        def wrapper(self, media_info, *args, **kwargs):
            lock = get_lock_manager().create_lock(_subscribe_dedup_key(kind, media_info, kwargs), ttl_seconds=30)
            if not lock.acquire():
                return 9
            try:
                return fn(self, media_info, *args, **kwargs)
            finally:
                lock.release()

        return wrapper

    return decorator


class SubscribeMovieRepositoryAdapter:
    """RSS电影订阅仓储适配器"""

    def __init__(self, repo: SubscribeRepository | None = None):
        self._repo = repo or SubscribeRepository()

    def get_all(
        self, state: str | None = None, rssid: int | None = None, user: UserContext | None = None
    ) -> list[SubscribeMovieEntity]:
        rows = self._repo.get_rss_movies(state=state, rssid=rssid, user=user)
        if not rows:
            return []
        return [entity for entity in [SubscribeMovieEntity.from_orm(r) for r in rows] if entity is not None]

    def get_id(
        self,
        title: str,
        year: str | None = None,
        tmdbid: str | None = None,
        user_id: int | None = None,
        content_profile: str | None = None,
    ) -> str | int | None:
        return self._repo.get_rss_movie_id(title, year, tmdbid, user_id, content_profile)

    def is_exists(self, title: str, year: str) -> bool:
        return self._repo.is_exists_rss_movie(title, year)

    def update_tmdb(self, rid: int, tmdbid: str, title: str, year: str, image: str, desc: str, note: str) -> None:
        self._repo.update_rss_movie_tmdb(rid, tmdbid, title, year, image, desc, note)

    def update_desc(self, rid: int, desc: str) -> None:
        self._repo.update_rss_movie_desc(rid, desc)

    def update_state(self, title: str | None, year: str | None, rssid: int | None, state: str) -> None:
        self._repo.update_rss_movie_state(title, year, rssid, state)

    def reset_stale_searching(self, cutoff: str) -> int:
        return self._repo.reset_stale_searching(cutoff)

    def schedule_rate_limit_retry(self, rssid: int | None, delay_seconds: int) -> None:
        self._repo.schedule_rate_limit_retry("movie", rssid, delay_seconds)

    # 兼容旧Repository方法名
    def update_subscribe_movie_state(
        self,
        title=None,
        year=None,
        rssid=None,
        state=SubscribeState.RUNNING.value,
    ) -> None:
        self.update_state(title, year, rssid, state)

    def update(self, rssid: int, user: UserContext | None = None, **kwargs) -> int:
        return self._repo.update_rss_movie(rssid, user=user, **kwargs)

    def update_filter_order(self, rssid: int, res_order: int) -> None:

        self._repo.update_rss_filter_order(ProviderMediaType.MOVIE.value, rssid, str(res_order))

    def get_filter_order(self, rssid: int) -> int:

        return self._repo.get_rss_overedition_order(ProviderMediaType.MOVIE.value, rssid)

    # 兼容旧Repository方法名
    def get_rss_overedition_order(self, rtype, rssid) -> int:
        return self.get_filter_order(rssid)

    def delete(
        self,
        title: str | None = None,
        year: str | None = None,
        rssid: int | None = None,
        tmdbid: str | None = None,
        user: UserContext | None = None,
    ) -> int:
        return self._repo.delete_rss_movie(title, year, rssid, tmdbid, user=user)

    @_serialize_subscribe_insert("movie")
    def insert(
        self,
        media_info,
        state=SubscribeState.PENDING.value,
        rss_sites=None,
        search_sites=None,
        over_edition=0,
        filter_restype=None,
        filter_pix=None,
        filter_team=None,
        filter_rule=None,
        filter_include=None,
        filter_exclude=None,
        filter_free=None,
        save_path=None,
        download_setting: int | None = -1,
        fuzzy_match=0,
        desc=None,
        note=None,
        keyword=None,
        user_id: int | None = None,
        identity_id: str | None = None,
        anchor_provider: str | None = None,
        anchor_external_id: str | None = None,
        content_profile: str | None = None,
        provider: str | None = None,
        metadata_ref: str | None = None,
        metadata_policy: str | None = None,
        naming_profile: str | None = None,
    ) -> int:
        return self._repo.insert_rss_movie(
            media_info=media_info,
            state=state,
            rss_sites=rss_sites,
            search_sites=search_sites,
            over_edition=over_edition,
            filter_restype=filter_restype,
            filter_pix=filter_pix,
            filter_team=filter_team,
            filter_rule=filter_rule,
            filter_include=filter_include,
            filter_exclude=filter_exclude,
            filter_free=filter_free,
            save_path=save_path,
            download_setting=download_setting if download_setting is not None else -1,
            fuzzy_match=fuzzy_match,
            desc=desc,
            note=note,
            keyword=keyword,
            user_id=user_id,
            identity_id=identity_id,
            anchor_provider=anchor_provider,
            anchor_external_id=anchor_external_id,
            content_profile=content_profile,
            provider=provider,
            metadata_ref=metadata_ref,
            metadata_policy=metadata_policy,
            naming_profile=naming_profile,
        )


class SubscribeTvRepositoryAdapter:
    """RSS剧集订阅仓储适配器"""

    def __init__(self, repo: SubscribeRepository | None = None):
        self._repo = repo or SubscribeRepository()

    def get_all(
        self, state: str | None = None, rssid: int | None = None, user: UserContext | None = None
    ) -> list[SubscribeTvEntity]:
        rows = self._repo.get_rss_tvs(state=state, rssid=rssid, user=user)
        if not rows:
            return []
        return [entity for entity in [SubscribeTvEntity.from_orm(r) for r in rows] if entity is not None]

    def get_id(
        self,
        title: str,
        year: str | None = None,
        season: int | str | None = None,
        tmdbid: str | None = None,
        user_id: int | None = None,
        content_profile: str | None = None,
    ) -> int | str | None:
        return self._repo.get_rss_tv_id(title, year, season, tmdbid, user_id, content_profile)

    def get_id_by_anchor(
        self,
        provider: str,
        external_id: str,
        season_number: int | None = None,
        content_profile: str | None = None,
        user_id: int | None = None,
    ) -> int | None:
        return self._repo.get_rss_tv_id_by_anchor(provider, external_id, season_number, content_profile, user_id)

    def is_exists(self, title: str, year: str, season_number: int | None = None) -> bool:
        return self._repo.is_exists_rss_tv(title, year, season_number)

    def update_tmdb(
        self, rid: int, tmdbid: str, title: str, year: str, total: int, lack: int, image: str, desc: str, note: str
    ) -> None:
        self._repo.update_rss_tv_tmdb(rid, tmdbid, title, year, total, lack, image, desc, note)

    def update_desc(self, rid: int, desc: str) -> None:
        self._repo.update_rss_tv_desc(rid, desc)

    def update_state(
        self, title: str | None, year: str | None, season: int | str | None, rssid: int | None, state: str
    ) -> None:
        self._repo.update_rss_tv_state(title, year, season, rssid, state)

    def schedule_rate_limit_retry(self, rssid: int | None, delay_seconds: int) -> None:
        self._repo.schedule_rate_limit_retry("tv", rssid, delay_seconds)

    # 兼容旧Repository方法名
    def update_subscribe_tv_state(
        self,
        title=None,
        year=None,
        season=None,
        rssid=None,
        state=SubscribeState.RUNNING.value,
    ) -> None:
        self.update_state(title, year, season, rssid, state)

    def update_lack(
        self,
        title: str | None,
        year: str | None,
        season: int | str | None,
        rssid: int | None,
        lack_episodes: list[int] | None,
    ) -> None:
        self._repo.update_rss_tv_lack(title, year, season, rssid, lack_episodes if lack_episodes is not None else [])

    def update_total(self, rssid: int, total_ep: int, lack_episodes: list[int] | None = None) -> None:
        self._repo.update_rss_tv_total(rssid, total_ep, lack_episodes)

    def update_filter_order(self, rssid: int, res_order: int) -> None:

        self._repo.update_rss_filter_order(ProviderMediaType.SERIES.value, rssid, str(res_order))

    def get_filter_order(self, rssid: int) -> int:

        return self._repo.get_rss_overedition_order(ProviderMediaType.SERIES.value, rssid)

    def delete(
        self,
        title: str | None = None,
        season: int | str | None = None,
        rssid: int | None = None,
        tmdbid: str | None = None,
        user: UserContext | None = None,
    ) -> int:
        return self._repo.delete_rss_tv(title, season, rssid, tmdbid, user=user)

    def update(self, rssid: int, user: UserContext | None = None, **kwargs) -> int:
        return self._repo.update_rss_tv(rssid, user=user, **kwargs)

    @_serialize_subscribe_insert("tv")
    def insert(
        self,
        media_info,
        total,
        lack=0,
        state=SubscribeState.PENDING.value,
        rss_sites=None,
        search_sites=None,
        over_edition=0,
        filter_restype=None,
        filter_pix=None,
        filter_team=None,
        filter_rule=None,
        filter_include=None,
        filter_exclude=None,
        filter_free=None,
        save_path=None,
        download_setting: int | None = -1,
        total_ep=None,
        current_ep=None,
        fuzzy_match=0,
        desc=None,
        note=None,
        keyword=None,
        user_id: int | None = None,
        identity_id: str | None = None,
        series_key: str | None = None,
        anchor_provider: str | None = None,
        anchor_external_id: str | None = None,
        content_profile: str | None = None,
        provider: str | None = None,
        metadata_ref: str | None = None,
        metadata_policy: str | None = None,
        naming_profile: str | None = None,
    ) -> int:
        return self._repo.insert_rss_tv(
            media_info=media_info,
            total=total,
            lack=lack,
            state=state,
            rss_sites=rss_sites,
            search_sites=search_sites,
            over_edition=over_edition,
            filter_restype=filter_restype,
            filter_pix=filter_pix,
            filter_team=filter_team,
            filter_rule=filter_rule,
            filter_include=filter_include,
            filter_exclude=filter_exclude,
            filter_free=filter_free,
            save_path=save_path,
            download_setting=download_setting if download_setting is not None else -1,
            total_ep=total_ep,
            current_ep=current_ep,
            fuzzy_match=fuzzy_match,
            desc=desc,
            note=note,
            keyword=keyword,
            user_id=user_id,
            identity_id=identity_id,
            series_key=series_key,
            anchor_provider=anchor_provider,
            anchor_external_id=anchor_external_id,
            content_profile=content_profile,
            provider=provider,
            metadata_ref=metadata_ref,
            metadata_policy=metadata_policy,
            naming_profile=naming_profile,
        )


class SubscribeTvEpisodeRepositoryAdapter:
    """RSS剧集分集仓储适配器"""

    def __init__(self, repo: SubscribeRepository | None = None):
        self._repo = repo or SubscribeRepository()

    # 兼容旧Repository方法名
    def update_rss_tv_episodes(self, rid, episodes) -> None:
        self.update(rid, episodes)

    # 兼容旧Repository方法名
    def get_rss_tv_episodes(self, rid: int) -> list[int] | None:
        return self.get(rid)

    def is_exists(self, rid: int) -> bool:
        return self._repo.is_exists_rss_tv_episodes(rid)

    def update(self, rid: int, episodes: list[int]) -> None:
        self._repo.update_rss_tv_episodes(rid, episodes)

    def get(self, rid: int) -> list[int] | None:
        return self._repo.get_rss_tv_episodes(rid)

    # 兼容旧Repository方法名
    def is_exists_rss_tv_episodes(self, rid: int) -> bool:
        return self.is_exists(rid)

    def delete(self, rid: int) -> None:
        self._repo.delete_rss_tv_episodes(rid)

    def delete_all(self) -> None:
        self._repo.truncate_rss_episodes()

    # 兼容旧Repository方法名
    def truncate_rss_episodes(self) -> None:
        self.delete_all()


class SubscribeHistoryRepositoryAdapter:
    """RSS历史仓储适配器"""

    def __init__(self, repo: SubscribeRepository | None = None):
        self._repo = repo or SubscribeRepository()

    # 兼容旧Repository方法名
    def insert_rss_history(
        self,
        rssid,
        rtype,
        name,
        year,
        tmdbid,
        image,
        desc,
        season=None,
        total=None,
        start=None,
        note="",
        **scope,
    ) -> None:
        self.insert(rssid, rtype, name, year, tmdbid, image, desc, season, total, start, note, **scope)

    # 兼容旧Repository方法名
    def check_rss_history(self, type_str, name, year, season) -> bool:
        return self.check_exists(type_str, name, year, season)

    def get_rss_history(self, rtype=None, rid=None):
        return self.get_all(rtype, rid)

    def delete_rss_history(self, rssid):
        self.delete(rssid)

    def get_all(
        self,
        rtype: str | None = None,
        rid: int | None = None,
        user: UserContext | None = None,
        content_profile: str | None = None,
    ) -> list[SubscribeHistoryEntity]:
        rows = self._repo.get_rss_history(rtype=rtype, rid=rid, user=user, content_profile=content_profile)
        if not rows:
            return []
        return [entity for entity in [SubscribeHistoryEntity.from_orm(r) for r in rows] if entity is not None]

    def is_exists(self, rssid: int | None) -> bool:
        if rssid is None:
            return False
        return self._repo.is_exists_rss_history(rssid)

    def check_exists(self, type_str: str, name: str, year: str, season: int | str | None) -> bool:
        return self._repo.check_rss_history(type_str, name, year, season)

    def insert(
        self,
        rssid: int,
        rtype: str,
        name: str,
        year: str,
        tmdbid: str,
        image: str,
        desc: str,
        season: int | str | None = None,
        total: int | None = None,
        start: int | None = None,
        note: str = "",
        user_id: int | None = None,
        *,
        anchor_provider: str | None = None,
        anchor_external_id: str | None = None,
        identity_id: str | None = None,
        content_profile: str | None = None,
        provider: str | None = None,
        metadata_ref: str | None = None,
        metadata_policy: str | None = None,
        naming_profile: str | None = None,
    ) -> None:
        self._repo.insert_rss_history(
            rssid,
            rtype,
            name,
            year,
            tmdbid,
            image,
            desc,
            season,
            str(total) if total is not None else None,
            str(start) if start is not None else None,
            note,
            user_id=user_id,
            anchor_provider=anchor_provider,
            anchor_external_id=anchor_external_id,
            identity_id=identity_id,
            content_profile=content_profile,
            provider=provider,
            metadata_ref=metadata_ref,
            metadata_policy=metadata_policy,
            naming_profile=naming_profile,
        )

    def upsert(
        self,
        rssid: int,
        rtype: str,
        name: str,
        year: str,
        tmdbid: str,
        image: str,
        desc: str,
        season: int | str | None = None,
        total: int | None = None,
        start: int | None = None,
        note: str = "",
        user_id: int | None = None,
        *,
        anchor_provider: str | None = None,
        anchor_external_id: str | None = None,
        identity_id: str | None = None,
        content_profile: str | None = None,
        provider: str | None = None,
        metadata_ref: str | None = None,
        metadata_policy: str | None = None,
        naming_profile: str | None = None,
    ) -> None:
        self._repo.upsert_rss_history(
            rssid,
            rtype,
            name,
            year,
            tmdbid,
            image,
            desc,
            season,
            str(total) if total is not None else None,
            str(start) if start is not None else None,
            note,
            user_id=user_id,
            anchor_provider=anchor_provider,
            anchor_external_id=anchor_external_id,
            identity_id=identity_id,
            content_profile=content_profile,
            provider=provider,
            metadata_ref=metadata_ref,
            metadata_policy=metadata_policy,
            naming_profile=naming_profile,
        )

    def delete(self, rssid: int | None) -> None:
        if rssid is None:
            return
        self._repo.delete_rss_history(rssid)
