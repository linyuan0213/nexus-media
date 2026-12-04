"""Subscribe history service — 订阅历史记录管理."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.domain.media_types import ProviderMediaType
from app.domain.season import season_number
from app.media.metadata.gateway import MetadataGateway
from app.schemas.auth import UserContext
from app.services.rss_processor import RssHelper
from app.services.subscribe_repo_adapter import SubscribeHistoryRepositoryAdapter

if TYPE_CHECKING:
    from app.services.subscribe_service import SubscribeService


class SubscribeHistoryService:
    """订阅历史服务 — 历史查询、删除、重做、清空."""

    def __init__(
        self,
        history_repo: SubscribeHistoryRepositoryAdapter,
        subscribe: SubscribeService,
        rss_helper: RssHelper,
        metadata_gateway: MetadataGateway | None = None,
    ):
        self._history_repo = history_repo
        self._subscribe = subscribe
        self._rss_helper = rss_helper
        self._metadata_gateway = metadata_gateway

    def get_history(
        self,
        mtype: str | None,
        user: UserContext | None = None,
        content_profile: str | None = None,
    ) -> list[dict]:
        """获取订阅历史记录（按媒体类型、内容画像和归属过滤）."""
        rows = []
        for rec in self._history_repo.get_all(rtype=mtype, user=user, content_profile=content_profile):
            item = rec.to_dict()
            provider = str(item.get("anchor_provider") or "").strip()
            actual_provider = str(item.get("provider") or "").strip()
            if provider in ("", "content_id"):
                provider = actual_provider
            label = (
                self._metadata_gateway.provider_display_name(provider)
                if provider and provider not in ("", "content_id") and self._metadata_gateway is not None
                else provider
            )
            item["provider_label"] = str(label or "") if provider not in ("", "content_id") else ""
            rows.append(item)
        return rows

    def delete(self, rssid: int | None, user: UserContext | None = None) -> None:
        """删除订阅历史记录（普通用户仅可删除自己的历史）."""
        if rssid is None:
            return
        if user is not None and not user.is_superadmin:
            if not self._history_repo.get_all(rid=rssid, user=user):
                return
        self._history_repo.delete(rssid)

    def redo(
        self,
        rssid: int | None,
        rtype: str,
        user: UserContext | None = None,
        content_profile: str | None = None,
    ) -> tuple[int, str]:
        """从历史记录重新订阅（保留内容画像、来源与锚点）."""
        if rssid is None:
            return -1, "缺少订阅ID"
        history = self._history_repo.get_all(rtype=rtype, rid=rssid, user=user)
        if not history:
            return -1, "订阅历史记录不存在"
        row = history[0]
        profile = str(content_profile or row.content_profile or "default")
        mtype = ProviderMediaType.MOVIE if rtype == ProviderMediaType.MOVIE.value else ProviderMediaType.SERIES
        if profile == "anime":
            mtype = ProviderMediaType.ANIME
        season_value = getattr(row, "season_number", None)
        if season_value is not None:
            season = int(season_value)
        elif row.season:
            season = season_number(row.season) or 1
        else:
            season = None
        anchor_provider = str(row.anchor_provider or "").strip()
        anchor_external = str(row.anchor_external_id or "").strip()
        metadata_ref = str(row.metadata_ref or "").strip() or None
        if anchor_provider and anchor_external:
            # 所有来源统一 provider:external，新增 provider 不需要改分支。
            mediaid = f"{anchor_provider}:{anchor_external}"
            metadata_ref = metadata_ref or mediaid
        elif metadata_ref:
            mediaid = metadata_ref
        else:
            # 仅旧数据迁移兼容；新订阅不会走到这里。
            mediaid = row.tmdb_id
        code, msg, _ = self._subscribe.add_rss_subscribe(
            mtype=mtype,
            name=row.name,
            year=row.year,
            channel="auto",
            season=season,
            mediaid=mediaid,
            metadata_ref=metadata_ref,
            provider=row.provider or anchor_provider or None,
            content_profile=profile,
            metadata_policy=row.metadata_policy,
            naming_profile=row.naming_profile,
            total_ep=row.total,
            current_ep=row.start,
            user_id=user.user_id if user else None,
        )
        if code == 0 or "已存在" in str(msg):
            # 重新订阅成功，或订阅仍在但历史残留：移除历史，保证幂等。
            self._history_repo.delete(row.id)
        if "已存在" in str(msg):
            return 0, "订阅已存在，已清理历史"
        return code, msg

    def truncate(self, user: UserContext) -> None:
        """清空当前用户的订阅历史，不触碰全局 RSS 去重缓存.

        管理员也按 USER_ID 限定，避免一个按钮产生“清空其他用户历史”的副作用。
        RSS 去重记录应走独立的系统维护入口，不在这里隐式清理。
        """
        for rec in self._history_repo.get_all(user=user):
            if rec.user_id == user.user_id:
                self._history_repo.delete(rec.id)
