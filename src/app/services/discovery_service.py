"""探索页发现服务：来源列表 + feed 聚合."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from app.core.exceptions import ValidationError
from app.media.display_image_policy import transform_display_image
from app.media.metadata.models import DiscoveryFeed, DiscoveryItem, DiscoveryPage
from app.media.metadata.providers.discovery_builtin import register_builtin_discovery_providers
from app.media.metadata.registry import MetadataRegistry
from app.media.metadata.registry import registry as global_registry
from app.services.library_presence_service import LibraryPresenceService

_GLOBAL_SORTS = {
    "rating_desc",
    "rating_asc",
    "year_desc",
    "year_asc",
    "release_date_desc",
    "release_date_asc",
}


_MAX_FINITE_ITEMS = 500


def _rating_value(item: DiscoveryItem) -> float | None:
    for value in item.rating.values():
        if value is not None:
            return float(value)
    return None


def _year_value(item: DiscoveryItem) -> int | None:
    return int(item.year) if item.year and item.year.isdigit() else None


def _sort_discovery_items(items: list[DiscoveryItem], sort: str) -> list[DiscoveryItem]:
    key = _rating_value if sort.startswith("rating") else _year_value
    present = [item for item in items if key(item) is not None]
    missing = [item for item in items if key(item) is None]
    present.sort(key=lambda item: key(item) or 0, reverse=sort.endswith("desc"))
    return [*present, *missing]


class DiscoveryService:
    """API → DiscoveryService → DiscoveryProvider."""

    def __init__(
        self,
        *,
        registry: MetadataRegistry | None = None,
        media_service: Any = None,
        media_server: Any = None,
        library_presence_service: LibraryPresenceService | None = None,
        register_builtins: bool = True,
        cache_ttl_seconds: int = 300,
    ) -> None:
        self._registry = registry or global_registry
        self._media_service = media_service
        self._media_server = media_server
        self._library_presence = library_presence_service or LibraryPresenceService(
            media_server=media_server,
            warm_in_background=False,
        )
        self._builtin_lock = threading.Lock()
        self._builtin_ready = not register_builtins
        self._cache_ttl = max(0, cache_ttl_seconds)
        self._cache: dict[str, tuple[datetime, DiscoveryPage]] = {}
        self._sorted_cache: dict[str, tuple[datetime, list[DiscoveryItem], dict]] = {}
        self._cache_lock = threading.Lock()

    def list_sources(
        self,
        *,
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_builtin()
        sources = []
        for provider in self._registry.list_discovery_providers():
            descriptor = provider.descriptor
            if descriptor.visibility == "private":
                required = getattr(descriptor, "required_permission", "") or "metadata:private:view"
                if not allow_private or (permissions is not None and required not in permissions):
                    continue
            sources.append(
                {
                    "provider": descriptor.provider_key,
                    "name": descriptor.display_name,
                    "visibility": descriptor.visibility,
                    "feeds": [feed.model_dump(mode="json") for feed in provider.feeds(None)],
                }
            )
        return sources

    def items(
        self,
        provider: str,
        feed: str,
        *,
        page: int = 1,
        filters: dict | None = None,
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> DiscoveryPage:
        self._ensure_builtin()
        target = self._registry.get_discovery_provider(provider)
        if target is None:
            raise ValidationError(f"未知发现来源: {provider}")
        if target.descriptor.visibility == "private":
            required = getattr(target.descriptor, "required_permission", "") or "metadata:private:view"
            if not allow_private:
                raise ValidationError(f"无权访问私有来源: {provider}")
            if permissions is not None and required not in permissions:
                raise ValidationError(f"缺少权限 {required}")
        feed_configs = {item.key: item for item in target.feeds(None)}
        if feed not in feed_configs:
            raise ValidationError(f"未知 feed: {provider}/{feed}")
        sort = str((filters or {}).get("sort") or "")
        if sort in _GLOBAL_SORTS and sort not in feed_configs[feed].supported_sorts:
            raise ValidationError(f"该来源不支持所选全局排序: {provider}/{feed}/{sort}")
        if sort in _GLOBAL_SORTS and feed_configs[feed].finite:
            return self._finite_sorted_items(
                target,
                feed_configs[feed],
                page=max(1, page),
                filters=filters or {},
                sort=sort,
            )
        cache_key = json.dumps(
            {"provider": provider, "feed": feed, "page": max(1, page), "filters": filters or {}},
            sort_keys=True,
            ensure_ascii=False,
        )
        cached = self._cache_get(cache_key)
        if cached is not None:
            # 入库状态是异步预热的，不能把第一次的 false 固化在页面缓存里。
            self._library_presence.annotate(cached.items)
            return cached
        try:
            result = target.items(feed, max(1, page), filters or {}, None)
        except Exception as exc:  # noqa: BLE001 - 插件抓取失败返回可重试错误页
            logger.warning(f"[Discovery] {provider}/{feed} 抓取失败: {exc}")
            return DiscoveryPage(
                items=[],
                page=max(1, page),
                error=str(exc)[:300] or "内容抓取失败",
                retryable=True,
            )
        result = self._dedupe_items(result)
        for discovery_item in result.items:
            profile = str(getattr(discovery_item, "content_profile", "") or "")
            if getattr(discovery_item, "poster", None):
                discovery_item.poster = transform_display_image(profile, str(discovery_item.poster))
            if getattr(discovery_item, "backdrop", None):
                discovery_item.backdrop = transform_display_image(profile, str(discovery_item.backdrop))
        self._library_presence.annotate(result.items)
        # 错误页不进入 5 分钟缓存，否则预热完成后用户仍会看到旧错误。
        if not result.error:
            self._cache_put(cache_key, result)
        return result

    def _finite_sorted_items(
        self,
        target: Any,
        feed: DiscoveryFeed,
        *,
        page: int,
        filters: dict,
        sort: str,
    ) -> DiscoveryPage:
        provider = target.descriptor.provider_key
        sorted_key = json.dumps(
            {"provider": provider, "feed": feed.key, "filters": filters, "sort": sort},
            sort_keys=True,
            ensure_ascii=False,
        )
        facets = {}
        with self._cache_lock:
            cached = self._sorted_cache.get(sorted_key)
            if cached is not None:
                created, cached_items, facets = cached
                if datetime.now() - created <= timedelta(seconds=self._cache_ttl):
                    sorted_items = cached_items
                else:
                    self._sorted_cache.pop(sorted_key, None)
                    sorted_items = None
            else:
                sorted_items = None
        if sorted_items is None:
            all_items: list[DiscoveryItem] = []
            upstream_filters = dict(filters)
            upstream_filters.pop("sort", None)
            for fetch_page in range(1, 26):
                try:
                    result = target.items(feed.key, fetch_page, upstream_filters, None)
                except Exception as exc:  # noqa: BLE001
                    return DiscoveryPage(items=[], page=page, error=str(exc)[:300], retryable=True)
                if result.error:
                    return result
                if fetch_page == 1:
                    facets = result.facets
                all_items.extend(result.items)
                if not result.has_more:
                    break
            else:
                return DiscoveryPage(
                    items=[],
                    page=page,
                    error="该榜单超过 500 条，暂不支持全局排序",
                    retryable=True,
                )
            if len(all_items) > _MAX_FINITE_ITEMS:
                return DiscoveryPage(
                    items=[],
                    page=page,
                    error="该榜单超过 500 条，暂不支持全局排序",
                    retryable=True,
                )
            all_items = self._dedupe_items(DiscoveryPage(items=all_items)).items
            sorted_items = _sort_discovery_items(all_items, sort)
            with self._cache_lock:
                if sorted_items:
                    self._sorted_cache[sorted_key] = (datetime.now(), sorted_items, facets)
        page_size = max(1, feed.page_size or 20)
        start = (page - 1) * page_size
        result = DiscoveryPage(
            items=sorted_items[start : start + page_size],
            page=page,
            has_more=start + page_size < len(sorted_items),
            facets=facets,
        )
        for discovery_item in result.items:
            profile = str(getattr(discovery_item, "content_profile", "") or "")
            if getattr(discovery_item, "poster", None):
                discovery_item.poster = transform_display_image(profile, str(discovery_item.poster))
            if getattr(discovery_item, "backdrop", None):
                discovery_item.backdrop = transform_display_image(profile, str(discovery_item.backdrop))
        self._library_presence.annotate(result.items)
        page_key = json.dumps(
            {"provider": provider, "feed": feed.key, "page": page, "filters": filters},
            sort_keys=True,
            ensure_ascii=False,
        )
        self._cache_put(page_key, result)
        return result

    @staticmethod
    def _dedupe_items(page: DiscoveryPage) -> DiscoveryPage:
        """按内容锚点去重，合并同番号的不同版本（如 Blu-ray / 通常版）."""
        seen: set[str] = set()
        items = []
        for item in page.items:
            anchor = item.anchor_ref
            if anchor is not None and anchor.external_id:
                key = f"{anchor.provider}:{anchor.external_id}"
            else:
                key = f"{item.provider}:{item.ref.external_id or item.title}"
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
        if len(items) == len(page.items):
            return page
        return page.model_copy(update={"items": items})

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()
            self._sorted_cache.clear()

    def _cache_get(self, key: str) -> DiscoveryPage | None:
        if not self._cache_ttl:
            return None
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            created, page = entry
            if datetime.now() - created > timedelta(seconds=self._cache_ttl):
                self._cache.pop(key, None)
                return None
            return page

    def _cache_put(self, key: str, page: DiscoveryPage) -> None:
        # 空页/错误页通常是站点挑战或瞬时失败，不缓存，避免一直显示无内容。
        if not self._cache_ttl or not page.items or page.error:
            return
        with self._cache_lock:
            self._cache[key] = (datetime.now(), page)

    def _ensure_builtin(self) -> None:
        if self._builtin_ready:
            return
        with self._builtin_lock:
            if self._builtin_ready:
                return
            register_builtin_discovery_providers(
                self._registry,
                media_service=self._media_service,
            )
            self._builtin_ready = True
