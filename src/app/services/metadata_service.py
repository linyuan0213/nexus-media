"""多源元数据业务服务（ADR-025）.

API 层只调用本服务；provider 注册、编排、快照持久化都在这里。
"""

from __future__ import annotations

import difflib
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

import log
from app.core.exceptions import ValidationError
from app.core.settings import settings
from app.db.repositories.media_identity_repository import MediaIdentityRepository
from app.db.repositories.person_identity_repository import PersonIdentityRepository
from app.domain.media_ref import MediaSubject
from app.domain.media_types import CORE_CONTENT_PROFILES, ProviderMediaType
from app.infrastructure.cache_system.metadata_cache import MetadataCache
from app.media.display_image_policy import transform_display_image
from app.media.metadata import (
    ANCHOR_POLICY,
    DEFAULT_POLICY_KEY,
    FieldValue,
    MediaMetadata,
    MetadataOrchestrator,
    MetadataPolicy,
    ProviderCapability,
    ProviderRef,
    SearchQuery,
    compute_snapshot_hash,
    resolve_policy,
)
from app.media.metadata.aliases import select_aliases
from app.media.metadata.errors import ProviderError, ProviderRateLimited, ProviderUnavailable
from app.media.metadata.legacy import parse_legacy_ref
from app.media.metadata.metrics import record_degraded, record_event, record_snapshot
from app.media.metadata.metrics import snapshot as metrics_snapshot
from app.media.metadata.providers import register_builtin_providers
from app.media.metadata.registry import MetadataRegistry
from app.media.metadata.registry import registry as global_registry
from app.services.identity_resolver import IdentityResolver
from app.utils import StringUtils
from app.utils.timeout import run_parallel_with_timeout, run_with_timeout

# 详情抓取硬超时：必须大于正常浏览器导航（约 20-30s），但不能无限挂起
METADATA_DETAIL_TIMEOUT = 45.0


class IdentityRepositoryProtocol(Protocol):
    def find_by_ref(
        self,
        provider: str,
        external_id: str,
        *,
        scope: str = "default",
        media_type: str | None = None,
    ) -> Any: ...

    def latest_snapshot(
        self,
        identity_id: str,
        *,
        policy_key: str | None = None,
        scope: str | None = None,
    ) -> Any: ...

    def get_overrides(self, identity_id: str, *, user_id: int | None = None) -> list[Any]: ...

    def set_parent(self, identity_id: str, parent_identity_id: str, season_number: int) -> bool: ...

    def upsert_override(
        self,
        identity_id: str,
        *,
        field_name: str,
        value: str,
        user_id: int | None = None,
        provider: str | None = None,
        external_id: str | None = None,
        locale: str | None = None,
        locked: bool = True,
    ) -> Any: ...

    def get_identity(self, identity_id: str) -> Any: ...

    def update_aliases(self, identity_id: str, aliases: list[str] | set[str]) -> bool: ...

    def replace_aliases(self, identity_id: str, aliases: list[str] | set[str]) -> bool: ...

    def list_refs(self, identity_id: str) -> list[Any]: ...

    def list_pending_links(self, *, limit: int = 100) -> list[Any]: ...

    def review_link(
        self,
        identity_id: str,
        *,
        provider: str,
        external_id: str,
        approve: bool,
        confidence: float = 1.0,
        scope: str = "default",
    ) -> Any: ...

    def merge_identity(self, source_id: str, target_id: str) -> bool: ...

    def ensure_identity(
        self,
        *,
        identity_id: str | None = None,
        media_type: str = "unknown",
        content_profile: str = "default",
        title: str | None = None,
        year: str | None = None,
    ) -> Any: ...

    def upsert_ref(
        self,
        identity_id: str,
        *,
        provider: str,
        external_id: str,
        media_type: str | None = None,
        scope: str = "default",
        url: str | None = None,
        confidence: float = 1.0,
        link_method: str = "exact_ref",
        link_confidence: float = 1.0,
        reviewed: bool = False,
        is_primary: bool = False,
    ) -> Any: ...

    def save_snapshot(
        self,
        identity_id: str,
        *,
        policy_key: str,
        content_profile: str,
        snapshot_hash: str,
        payload: dict[str, Any],
        scope: str = "default",
        providers: list[str] | None = None,
        status: str = "ok",
    ) -> Any: ...


@dataclass(frozen=True)
class SubscriptionIdentityFields:
    identity_id: str | None = None
    anchor_provider: str | None = None
    anchor_external_id: str | None = None
    content_profile: str | None = None
    metadata_policy: str | None = None
    naming_profile: str | None = None

    def as_kwargs(self) -> dict[str, str | None]:
        return {
            "identity_id": self.identity_id,
            "anchor_provider": self.anchor_provider,
            "anchor_external_id": self.anchor_external_id,
            "content_profile": self.content_profile,
            "metadata_policy": self.metadata_policy,
            "naming_profile": self.naming_profile,
        }


@dataclass
class MetadataPreviewResult:
    metadata: MediaMetadata | None
    errors: list[ProviderError] = field(default_factory=list)

    @property
    def degraded(self) -> bool:
        return bool(self.errors)


DETAIL_CACHE_VERSION = 3


def _policy_title_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _policy_title_matches(candidate: Any, expected: str) -> bool:
    key = _policy_title_key(candidate)
    target = _policy_title_key(expected)
    if not key or not target:
        return True
    return key == target


class MetadataService:
    """元数据预览与快照保存."""

    def __init__(
        self,
        *,
        registry: MetadataRegistry | None = None,
        identity_repo: IdentityRepositoryProtocol | None = None,
        person_repo: PersonIdentityRepository | None = None,
        media_service: Any = None,
        system_default_policy: str | None = None,
        register_builtins: bool = True,
    ) -> None:
        self._registry = registry or global_registry
        self._orchestrator = MetadataOrchestrator(self._registry)
        self._identity_repo = identity_repo or MediaIdentityRepository()
        self._resolver = IdentityResolver(repository=self._identity_repo)
        self._person_repo = person_repo or PersonIdentityRepository()
        self._media_service = media_service
        self._system_default_policy = system_default_policy
        self._builtin_lock = threading.Lock()
        self._builtin_ready = not register_builtins
        # 同一条目详情并发去重：详情页反复刷新时只允许一个浏览器抓取。
        self._inflight_lock = threading.Lock()
        self._inflight: dict[str, Future[Any]] = {}
        self._detail_cache = MetadataCache(prefix="detail")
        self._search_cache = MetadataCache(prefix="search")
        self._episodes_cache = MetadataCache(prefix="episodes")
        self._detail_version_lock = threading.Lock()
        self._anchor_cache: dict[tuple, tuple[float, str, str]] = {}
        self._anchor_locks: dict[tuple, threading.Lock] = {}
        self._anchor_locks_guard = threading.Lock()

    @property
    def system_default_policy(self) -> str:
        """优先使用显式注入值，否则读取当前系统配置。"""
        return self._system_default_policy or settings.media.metadata_default_policy or "tmdb_primary"

    @staticmethod
    def _profile_policies() -> dict[str, str]:
        raw = getattr(settings.media, "metadata_policy_by_profile", None)
        if not isinstance(raw, dict):
            return {}
        result: dict[str, str] = {}
        for profile, policy in raw.items():
            profile_text = str(profile or "").strip()
            policy_text = str(policy or "").strip()
            if profile_text and policy_text:
                result[profile_text] = policy_text
        return result

    def preview(
        self,
        refs: list[ProviderRef],
        *,
        policy: str | None = None,
        anchor_provider: str | None = None,
        content_profile: str = "default",
        media_type: ProviderMediaType | None = None,
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> MetadataPreviewResult:
        self._ensure_builtin()
        self._check_visibility(refs, allow_private=allow_private, permissions=permissions)
        try:
            resolved = resolve_policy(
                policy,
                anchor_provider=anchor_provider,
                system_default=self.system_default_policy,
            )
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        result = self._orchestrator.compose(
            identity_id="preview",
            refs=refs,
            policy=resolved,
            media_type=media_type,
            content_profile=content_profile,
        )
        if result.errors:
            record_degraded()
        return MetadataPreviewResult(metadata=result.metadata, errors=result.errors)

    def link_subscription(
        self,
        media_info: Any,
        *,
        media_type: ProviderMediaType,
        mediaid: str | None = None,
        content_profile: str | None = None,
        metadata_policy: str | None = None,
        naming_profile: str | None = None,
    ) -> SubscriptionIdentityFields:
        """把订阅的旧 ID 映射为 identity；失败不阻断订阅创建.

        mediaid 是用户实际点击的卡片引用，优先级高于 media_info.tmdb_id，
        保证「豆瓣卡片订阅」的 anchor 仍是豆瓣。
        """
        explicit_anchor_provider = str(getattr(media_info, "anchor_provider", "") or "")
        explicit_anchor_external = str(getattr(media_info, "anchor_external_id", "") or "")
        if mediaid:
            raw_id = mediaid
        elif explicit_anchor_provider and explicit_anchor_external:
            raw_id = f"{explicit_anchor_provider}:{explicit_anchor_external}"
        else:
            raw_id = getattr(media_info, "tmdb_id", None)
        anchor = parse_legacy_ref(str(raw_id) if raw_id is not None else None, media_type)
        profile = (
            content_profile
            or str(getattr(media_info, "content_profile", "") or "")
            or ("anime" if media_type == ProviderMediaType.ANIME else "default")
        )
        fallback_provider = str(getattr(media_info, "anchor_provider", "") or "")
        fallback_external = str(getattr(media_info, "anchor_external_id", "") or "")
        if anchor is None and fallback_provider and fallback_external:
            anchor = ProviderRef(
                provider=fallback_provider,
                external_id=fallback_external,
                media_type=media_type,
            )
        if anchor is None:
            default_policy = metadata_policy or (
                f"provider_only:{profile}"
                if profile != "default" and self._registry.get_provider(profile) is not None
                else None
            )
            return SubscriptionIdentityFields(
                content_profile=profile,
                metadata_policy=default_policy,
                naming_profile=naming_profile,
            )

        refs = [anchor]
        matched = parse_legacy_ref(
            str(getattr(media_info, "tmdb_id", "") or ""),
            media_type,
        )
        season_num = 0
        if media_type in (ProviderMediaType.SERIES, ProviderMediaType.ANIME):
            season_num = int(getattr(media_info, "get_season_seq", lambda: 0)() or 0)
        if matched is not None and season_num and anchor.provider != "tmdb" and matched.provider == "tmdb":
            matched = matched.model_copy(update={"scope": f"season={season_num}"})
        if matched is not None and (matched.provider, matched.external_id, matched.scope) != (
            anchor.provider,
            anchor.external_id,
            anchor.scope,
        ):
            refs.append(matched)
        media_anchor_provider = str(getattr(media_info, "anchor_provider", "") or "")
        media_anchor_external = str(getattr(media_info, "anchor_external_id", "") or "")
        if (
            media_anchor_provider
            and media_anchor_external
            and all(
                (item.provider, item.external_id, item.scope)
                != (media_anchor_provider, media_anchor_external, "default")
                for item in refs
            )
        ):
            refs.append(
                ProviderRef(
                    provider=media_anchor_provider,
                    external_id=media_anchor_external,
                    media_type=media_type,
                    scope="default",
                )
            )

        try:
            matches = []
            for ref in refs:
                found = self._identity_repo.find_by_ref(
                    ref.provider,
                    ref.external_id,
                    scope=ref.scope,
                    media_type=ref.media_type.value if ref.media_type else None,
                )
                if found is not None and all(item.IDENTITY_ID != found.IDENTITY_ID for item in matches):
                    matches.append(found)

            anchor_match = self._identity_repo.find_by_ref(
                anchor.provider,
                anchor.external_id,
                scope=anchor.scope,
                media_type=anchor.media_type.value if anchor.media_type else None,
            )
            if anchor_match is not None:
                identity = anchor_match
            elif matches:
                # 显式 anchor 尚未落库时沿用已有 ref 的身份，但绝不自动 merge。
                identity = matches[0]
            else:
                identity = self._identity_repo.ensure_identity(
                    media_type=media_type.value,
                    content_profile=profile,
                    title=getattr(media_info, "title", None),
                    year=getattr(media_info, "year", None),
                )

            linked_refs = []
            for ref in refs:
                found = self._identity_repo.find_by_ref(
                    ref.provider,
                    ref.external_id,
                    scope=ref.scope,
                    media_type=ref.media_type.value if ref.media_type else None,
                )
                if found is not None and found.IDENTITY_ID != identity.IDENTITY_ID:
                    log.warn(
                        f"[Metadata]订阅引用属于其他身份，跳过自动合并 "
                        f"{ref.provider}:{ref.external_id} -> {identity.IDENTITY_ID}"
                    )
                    continue
                try:
                    self._identity_repo.upsert_ref(
                        identity.IDENTITY_ID,
                        provider=ref.provider,
                        external_id=ref.external_id,
                        media_type=media_type.value,
                        scope=ref.scope,
                        link_method="subscription",
                        link_confidence=0.9 if ref is anchor else 0.75,
                        reviewed=False,
                        is_primary=ref is anchor,
                    )
                    linked_refs.append(ref)
                except ValueError as exc:
                    log.warn(f"[Metadata]订阅引用冲突，保留已有身份 {ref.provider}:{ref.external_id}: {exc}")
            # 显式公共策略会把订阅锚点切到对应来源；只做字段排序无法实现
            # “从 TMDB 卡片订阅但以豆瓣为主”。
            target_provider = {
                "tmdb_primary": "tmdb",
                "douban_primary": "douban",
                "bangumi_primary": "bangumi",
            }.get(str(metadata_policy or ""))
            if target_provider and target_provider != anchor.provider:
                title = str(getattr(media_info, "title", "") or "").strip()
                if title:
                    hits = self.search(
                        query=title,
                        provider=target_provider,
                        media_type=media_type,
                        content_profile=profile,
                        limit=5,
                    )
                    for hit in hits or []:
                        ref_data = hit.get("ref") or {}
                        provider = str(ref_data.get("provider") or hit.get("provider") or "")
                        external = str(ref_data.get("external_id") or hit.get("external_id") or "")
                        if provider != target_provider or not external:
                            continue
                        if not _policy_title_matches(hit.get("title") or hit.get("name"), title):
                            # 同名/近似结果不自动切换，避免“豆瓣为主”切到错误作品。
                            continue
                        found = self._identity_repo.find_by_ref(
                            provider,
                            external,
                            scope="default",
                            media_type=media_type.value,
                        )
                        if found is not None and found.IDENTITY_ID != identity.IDENTITY_ID:
                            # 用户显式选择“豆瓣为主/Bangumi 为主”时，只有标题
                            # 完全匹配才允许合并；这是显式策略，不是自动猜测。
                            log.info(
                                f"[Metadata]显式策略合并身份 "
                                f"{found.IDENTITY_ID} -> {identity.IDENTITY_ID} ({provider}:{external})"
                            )
                            self._identity_repo.merge_identity(found.IDENTITY_ID, identity.IDENTITY_ID)
                        self._identity_repo.upsert_ref(
                            identity.IDENTITY_ID,
                            provider=provider,
                            external_id=external,
                            media_type=media_type.value,
                            scope="default",
                            link_method="subscription_policy",
                            link_confidence=0.85,
                            reviewed=False,
                            is_primary=False,
                        )
                        anchor = ProviderRef(
                            provider=provider,
                            external_id=external,
                            media_type=media_type,
                        )
                        linked_refs.append(anchor)
                        break
            self._link_parent_identity(
                identity,
                linked_refs,
                media_type,
                season_num,
                getattr(media_info, "title", None),
                getattr(media_info, "year", None),
            )
            if metadata_policy:
                policy_key = metadata_policy
            elif profile != "default" and self._registry.get_provider(profile) is not None:
                policy_key = f"provider_only:{profile}"
            else:
                policy_key = resolve_policy(
                    None,
                    anchor_provider=anchor.provider,
                    system_default=self.system_default_policy,
                ).key
            return SubscriptionIdentityFields(
                identity_id=identity.IDENTITY_ID,
                anchor_provider=anchor.provider,
                anchor_external_id=anchor.external_id,
                content_profile=profile,
                metadata_policy=policy_key,
                naming_profile=naming_profile,
            )
        except Exception as exc:  # noqa: BLE001 - 双写失败不阻断旧订阅创建
            log.warn(f"[Metadata]订阅身份双写失败 {anchor.provider}:{anchor.external_id}: {exc}")
            return SubscriptionIdentityFields(
                anchor_provider=anchor.provider,
                anchor_external_id=anchor.external_id,
                content_profile=profile,
                metadata_policy=metadata_policy,
                naming_profile=naming_profile,
            )

    def hydrate_media(self, media_info: Any) -> bool:
        """按已有锚点补齐 media_info 图片，不直接依赖任何具体 provider."""
        refs: list[tuple[str, str]] = []
        anchor = str(getattr(media_info, "anchor_provider", "") or "")
        anchor_id = str(getattr(media_info, "anchor_external_id", "") or "")
        if anchor and anchor_id:
            refs.append((anchor, anchor_id))
        douban_id = str(getattr(media_info, "douban_id", "") or "")
        if douban_id:
            refs.append(("douban", douban_id))
        tmdb_id = str(getattr(media_info, "tmdb_id", "") or "")
        if tmdb_id.isdigit():
            refs.append(("tmdb", tmdb_id))
        seen: set[tuple[str, str]] = set()
        for provider, external_id in refs:
            if (provider, external_id) in seen:
                continue
            seen.add((provider, external_id))
            try:
                record = self.lookup(
                    provider=provider,
                    external_id=external_id,
                    media_type=getattr(media_info, "type", None),
                    scope=str(getattr(media_info, "content_profile", "") or "default"),
                    content_profile=str(getattr(media_info, "content_profile", "") or ""),
                    allow_private=True,
                )
            except Exception:  # noqa: BLE001
                continue
            images = record.get("images") if isinstance(record, dict) else getattr(record, "images", {})
            images = images or {}
            poster = images.get("poster") or []
            if poster:
                asset = poster[0]
                media_info.poster_path = asset.get("url") if isinstance(asset, dict) else getattr(asset, "url", None)
                fanart = images.get("fanart") or []
                if fanart:
                    first = fanart[0]
                    media_info.fanart_backdrop = (
                        first.get("url") if isinstance(first, dict) else getattr(first, "url", None)
                    )
                return True
        return False

    def identify_anchor(
        self,
        media_info: Any,
        *,
        policy: str | None = None,
        media_type: ProviderMediaType | None = None,
    ) -> bool:
        """按系统策略为普通媒体选择主源锚点，失败时按回退链尝试。

        返回 True 表示找到了新的主源并写入 media_info.anchor_*。
        """
        self._ensure_builtin()
        profile = str(getattr(media_info, "content_profile", "") or "default").strip().lower() or "default"
        if profile not in CORE_CONTENT_PROFILES:
            return False
        # 手动转移/订阅已显式给出锚点时，不允许再按系统默认策略改写成 TMDB。
        if getattr(media_info, "anchor_provider", None) and getattr(media_info, "anchor_external_id", None):
            return False
        explicit_policy = str(policy or getattr(media_info, "metadata_policy", "") or "").strip() or None
        try:
            effective_policy = self.get_policy(explicit_policy, content_profile=profile)
        except ValueError as exc:
            log.warn(f"[Metadata]无效元数据策略 {explicit_policy}: {exc}")
            return False
        policy_key = effective_policy.key
        candidates = sorted(
            self._registry.list_providers(
                capability=ProviderCapability.SEARCH,
                visibility="public",
            ),
            key=lambda item: int(getattr(item.descriptor, "subscription_order", 100)),
        )
        if not candidates:
            return False
        primary = effective_policy.primary
        if not any(item.descriptor.provider_key == primary for item in candidates):
            primary = candidates[0].descriptor.provider_key
        anchor_provider = str(getattr(media_info, "anchor_provider", "") or "")
        if not anchor_provider and getattr(media_info, f"{primary}_id", None):
            return False
        order = [
            primary,
            *[item.descriptor.provider_key for item in candidates if item.descriptor.provider_key != primary],
        ]
        title = str(
            getattr(media_info, "title", "")
            or getattr(media_info, "get_title_string", lambda: "")()
            or getattr(media_info, "org_string", "")
            or ""
        ).strip()
        if not title:
            return False
        fallback_type = ProviderMediaType.ANIME if profile == "anime" else ProviderMediaType.MOVIE
        target_type = media_type or getattr(media_info, "type", None) or fallback_type
        cache_key = (
            policy_key,
            profile,
            title.casefold(),
            str(getattr(media_info, "year", "") or ""),
            target_type.value,
        )
        cached = self._anchor_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 300:
            _, cached_provider, cached_external = cached
            media_info.anchor_provider = cached_provider
            media_info.anchor_external_id = cached_external
            if cached_provider == "bangumi":
                media_info.type = ProviderMediaType.ANIME
                media_info.content_profile = "anime"
            return True
        with self._anchor_locks_guard:
            anchor_lock = self._anchor_locks.setdefault(cache_key, threading.Lock())
        with anchor_lock:
            # 双检：等待同一标题的其他线程完成搜索后直接复用缓存。
            cached = self._anchor_cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < 300:
                _, cached_provider, cached_external = cached
                media_info.anchor_provider = cached_provider
                media_info.anchor_external_id = cached_external
                if cached_provider == "bangumi":
                    media_info.type = ProviderMediaType.ANIME
                    media_info.content_profile = "anime"
                return True
            return self._identify_anchor_search(
                media_info,
                policy_key=policy_key,
                title=title,
                target_type=target_type,
                order=order,
                cache_key=cache_key,
            )

    def _identify_anchor_search(
        self,
        media_info: Any,
        *,
        policy_key: str,
        title: str,
        target_type: ProviderMediaType,
        order: list[str],
        cache_key: tuple,
    ) -> bool:
        for provider in order:
            provider_obj = self._registry.get_provider(provider)
            descriptor = getattr(provider_obj, "descriptor", None)
            content_profile = str(getattr(descriptor, "default_content_profile", "") or "default")
            try:
                hits = self.search(
                    query=title,
                    provider=provider,
                    media_type=target_type,
                    content_profile=content_profile,
                    limit=5,
                )
            except Exception as exc:  # noqa: BLE001
                log.debug(f"[Metadata]主源识别失败 {provider}: {exc}")
                continue
            if not hits:
                continue
            year = str(getattr(media_info, "year", "") or "")
            normalized = re.sub(r"[\W_]+", "", title.casefold())

            def _score(item: dict) -> float:
                candidate = re.sub(
                    r"[\W_]+",
                    "",
                    str(item.get("title") or item.get("name") or "").casefold(),
                )
                score = difflib.SequenceMatcher(None, normalized, candidate).ratio() if normalized else 0.0
                item_year = str(item.get("year") or "")
                if year and item_year:
                    score += 0.25 if year == item_year else -0.15
                return score

            ranked = sorted(hits, key=_score, reverse=True)
            hit = ranked[0]
            if _score(hit) < 0.55:
                log.debug(f"[Metadata]主源 {provider} 标题匹配度过低: {hit.get('title')}")
                continue
            ref = hit.get("ref") or {}
            external_id = str(ref.get("external_id") or "")
            if not external_id:
                continue
            media_info.anchor_provider = provider
            media_info.anchor_external_id = external_id
            self._anchor_cache[cache_key] = (time.monotonic(), provider, external_id)
            if content_profile == "anime":
                media_info.type = ProviderMediaType.ANIME
                media_info.content_profile = content_profile
            log.info(f"[Metadata]主源策略 {policy_key} 命中 {provider}:{external_id}")
            return True
        return False

        return False

    def compose_for_media(
        self,
        media_info: Any,
        *,
        policy: str | None = None,
        anchor_provider: str | None = None,
        content_profile: str | None = None,
        with_episodes: bool = False,
        persist: bool = False,
        max_age_seconds: int = 0,
        locked: dict[str, FieldValue] | None = None,
        user_id: int | None = None,
        refs_override: list[ProviderRef] | None = None,
    ) -> MediaMetadata | None:
        """为现有 MediaInfo 构建快照（无 TMDB 场景的刮削入口）.

        with_episodes=True 时按需展开分集（豆瓣 HTML 较慢，仅供刮削后台调用）。
        """
        self._ensure_builtin()
        media_type = getattr(media_info, "type", None) or ProviderMediaType.UNKNOWN
        anchor_provider = anchor_provider or str(getattr(media_info, "anchor_provider", "") or "")
        anchor_external = str(getattr(media_info, "anchor_external_id", "") or "")
        ref = parse_legacy_ref(str(getattr(media_info, "tmdb_id", "") or ""), media_type)
        refs = []
        season = None
        if media_type in {ProviderMediaType.SERIES, ProviderMediaType.ANIME}:
            try:
                season = int(getattr(media_info, "get_season_seq", lambda: 0)() or 0) or None
            except TypeError, ValueError:
                season = None
        if ref is not None:
            if season:
                ref = ref.model_copy(update={"scope": f"season={season}"})
            refs.append(ref)
        if (
            anchor_provider
            and anchor_external
            and all((item.provider, item.external_id) != (anchor_provider, anchor_external) for item in refs)
        ):
            refs.append(
                ProviderRef(
                    provider=anchor_provider,
                    external_id=anchor_external,
                    media_type=media_type,
                )
            )
        legacy_ref = media_info.get_media_ref() if hasattr(media_info, "get_media_ref") else None
        if legacy_ref is not None and all(
            (item.provider, item.external_id) != (legacy_ref.provider, legacy_ref.external_id) for item in refs
        ):
            refs.append(
                ProviderRef(
                    provider=legacy_ref.provider,
                    external_id=legacy_ref.external_id,
                    media_type=media_type,
                )
            )
        if anchor_provider:
            for index, item in enumerate(refs):
                if item.provider == anchor_provider:
                    refs.insert(0, refs.pop(index))
                    break
        if refs_override is not None:
            refs = list(refs_override)
        media_profile = getattr(media_info, "content_profile", "default") or "default"
        anchor_external = getattr(media_info, "anchor_external_id", None)
        if (
            refs_override is None
            and media_profile != "default"
            and anchor_external
            and self._registry.get_provider(media_profile) is not None
        ):
            refs = [
                ProviderRef(
                    provider=media_profile,
                    external_id=str(anchor_external),
                    media_type=media_type,
                )
            ]
        if not refs:
            return None

        anchor = anchor_provider or refs[0].provider
        profile = content_profile or media_profile or ("anime" if media_type == ProviderMediaType.ANIME else "default")
        profile_policies = self._profile_policies()
        effective_policy = policy
        # 系统默认 tmdb_primary 不应覆盖明确的非 TMDB 锚点策略；
        # 否则豆瓣/Bangumi 转移后 NFO 主身份会变成 TMDB。
        if (
            anchor in ANCHOR_POLICY
            and anchor != "tmdb"
            and effective_policy in (None, "", self.system_default_policy, DEFAULT_POLICY_KEY)
        ):
            effective_policy = None
        if refs_override and media_profile != "default":
            effective_policy = f"provider_only:{refs[0].provider}"
        elif (
            refs_override is None
            and media_profile != "default"
            and self._registry.get_provider(media_profile) is not None
            and effective_policy in (None, "", self.system_default_policy, DEFAULT_POLICY_KEY)
        ):
            # 旧自定义画像订阅可能仍存着系统默认 tmdb_primary；必须回到自身 provider
            effective_policy = f"provider_only:{media_profile}"
        try:
            if refs[0].provider == media_profile and media_profile != "default":
                resolved = resolve_policy(
                    effective_policy or f"provider_only:{media_profile}",
                    anchor_provider=anchor,
                    content_profile=profile,
                    profile_policies=profile_policies,
                    system_default=self.system_default_policy,
                )
            else:
                resolved = resolve_policy(
                    effective_policy,
                    anchor_provider=anchor,
                    content_profile=profile,
                    profile_policies=profile_policies,
                    system_default=self.system_default_policy,
                )
        except ValueError:
            resolved = self.get_policy(None, anchor_provider=anchor, content_profile=profile)
        identity = self._resolve_identity(media_info, refs, media_type, profile, persist=persist)
        identity_id = identity.IDENTITY_ID if identity is not None else "preview"

        snapshot_scope = f"season={season}" if season else "default"
        if identity is not None and max_age_seconds > 0 and user_id is None:
            cached = self._identity_repo.latest_snapshot(identity_id, policy_key=resolved.key, scope=snapshot_scope)
            if cached is not None and datetime.now() - cached.CREATED_AT <= timedelta(seconds=max_age_seconds):
                try:
                    cached_metadata = MediaMetadata.model_validate_json(cached.PAYLOAD)
                    # 旧版本可能落库了没有标题/图片的空快照，不能继续复用。
                    cached_ok = bool(cached_metadata.fields.get("title"))
                    if cached_ok and not cached_metadata.images:
                        cached_ok = not self._refs_support_images(refs)
                    if (
                        cached_ok
                        and media_type in {ProviderMediaType.MOVIE, ProviderMediaType.SERIES, ProviderMediaType.ANIME}
                        and self._refs_support_images(refs)
                        and not (cached_metadata.images or {}).get("poster")
                    ):
                        # 只有 fanart/截图时仍视为不完整：海报是媒体库卡片的核心图。
                        cached_ok = False
                    if cached_ok:
                        self._attach_source_hints(cached_metadata, media_info)
                        return cached_metadata
                    log.debug("[Metadata]旧快照缺少标题/图片，重新合成")
                except Exception as exc:  # noqa: BLE001 - 旧快照结构不兼容时重新合成
                    log.debug(f"[Metadata]忽略旧快照: {exc}")

        if locked is None and identity is not None:
            locked = self._load_locked_fields(identity_id, user_id=user_id)

        result = self._orchestrator.compose(
            identity_id=identity_id,
            refs=refs,
            policy=resolved,
            media_type=media_type,
            content_profile=profile,
            scope=snapshot_scope,
            locked=locked,
        )
        metadata = result.metadata
        if metadata is not None:
            self._attach_source_hints(metadata, media_info)
        if with_episodes and metadata is not None and media_type in {ProviderMediaType.SERIES, ProviderMediaType.ANIME}:
            target_seasons = [season] if season else [item.season_number for item in metadata.seasons] or [1]
            for target_season in target_seasons:
                if any(item.season_number == target_season for item in metadata.episodes):
                    continue
                for ref in sorted(refs, key=lambda item: self._source_tier_rank(item.provider)):
                    provider = self._registry.get_provider(ref.provider)
                    if provider is None:
                        continue
                    try:
                        episodes = provider.episodes(ref, target_season, None)
                    except Exception as exc:  # noqa: BLE001 - 分集失败不阻断刮削
                        log.warn(f"[Metadata]分集展开失败 {ref.provider}:{ref.external_id}: {exc}")
                        continue
                    if episodes:
                        metadata.episodes.extend(episodes)
                        break
        if identity is not None and metadata is not None:
            title_field = metadata.fields.get("title")
            original_field = metadata.fields.get("original_title")
            language_field = metadata.fields.get("original_language")
            alias_values = select_aliases(
                getattr(title_field, "value", None),
                getattr(original_field, "value", None),
                metadata.aliases,
                countries=metadata.countries,
                original_language=getattr(language_field, "value", None),
            )
            if alias_values:
                try:
                    self._identity_repo.replace_aliases(identity.IDENTITY_ID, alias_values)
                except Exception as exc:  # noqa: BLE001 - 别名持久化失败不影响刮削
                    log.debug(f"[Metadata]别名落库失败 {identity.IDENTITY_ID}: {exc}")
        if identity is not None and metadata is not None:
            self._merge_identity_refs(metadata, identity_id)
        if persist and identity is not None and metadata is not None and user_id is None:
            try:
                self._persist_snapshot(identity, metadata, resolved.key, refs, scope=snapshot_scope)
            except Exception as exc:  # noqa: BLE001
                log.warn(f"[Metadata]快照落库失败 {identity.IDENTITY_ID}: {exc}")
        if result.errors:
            record_degraded()
        return metadata

    @staticmethod
    def _attach_source_hints(metadata: MediaMetadata, media_info: Any) -> None:
        """把下载站点携带的标签/描述送入快照，供插件判断版本性质。"""
        labels = getattr(media_info, "labels", None)
        if isinstance(labels, str):
            labels = [item for item in labels.replace("，", ",").replace("|", ",").split(",") if item.strip()]
        if isinstance(labels, (list, tuple, set)):
            values = [str(item).strip() for item in labels if str(item).strip()]
            if values:
                metadata.extra["source.labels"] = values
        description = getattr(media_info, "description", None) or getattr(media_info, "org_string", None)
        if description:
            metadata.extra["source.description"] = str(description)

    def _refs_support_images(self, refs: list[ProviderRef]) -> bool:
        """判断引用中的 provider 是否本应提供图片，用于识别旧空快照."""
        for ref in refs:
            provider = self._registry.get_provider(ref.provider)
            if provider is not None and ProviderCapability.IMAGES in provider.descriptor.capabilities:
                return True
        return False

    def _merge_identity_refs(self, metadata: MediaMetadata, identity_id: str) -> None:
        """把 identity 已关联的 provider refs 补充进快照，不触发额外元数据抓取."""
        if not identity_id or identity_id == "preview":
            return
        existing = {(str(ref.provider or "").strip(), str(ref.external_id or "").strip()) for ref in metadata.refs}
        try:
            rows = self._identity_repo.list_refs(identity_id) or []
        except Exception as exc:  # noqa: BLE001 - 关联 refs 读取失败不影响主快照
            log.debug(f"[Metadata]读取 identity refs 失败 {identity_id}: {exc}")
            return
        changed = False
        for row in rows:
            provider = str(getattr(row, "PROVIDER", None) or getattr(row, "provider", None) or "").strip()
            external_id = str(getattr(row, "EXTERNAL_ID", None) or getattr(row, "external_id", None) or "").strip()
            key = (provider, external_id)
            if not provider or not external_id or key in existing:
                continue
            raw_type = getattr(row, "MEDIA_TYPE", None) or getattr(row, "media_type", None)
            parsed_type = ProviderMediaType.from_value(raw_type)
            media_type = parsed_type if parsed_type != ProviderMediaType.UNKNOWN else metadata.media_type
            scope = str(getattr(row, "SCOPE", None) or getattr(row, "scope", None) or "default")
            metadata.refs.append(
                ProviderRef(
                    provider=provider,
                    external_id=external_id,
                    media_type=media_type,
                    scope=scope,
                )
            )
            existing.add(key)
            changed = True
        if changed:
            metadata.snapshot_hash = compute_snapshot_hash(metadata)

    def _resolve_identity(
        self,
        media_info: Any,
        refs: list[ProviderRef],
        media_type: ProviderMediaType,
        profile: str,
        *,
        persist: bool,
    ):
        anchor = refs[0]
        resolved = self._resolver.resolve_values(
            provider=anchor.provider,
            external_id=anchor.external_id,
            title=getattr(media_info, "title", None),
            year=getattr(media_info, "year", None),
            media_type=media_type.value,
            content_profile=profile,
            scope=anchor.scope or "default",
            allow_local=False,
            create=persist,
        )
        if not resolved.identity_id:
            return None
        identity = resolved.identity or self._identity_repo.get_identity(resolved.identity_id)
        if identity is None:
            return None
        for ref in refs:
            self._identity_repo.upsert_ref(
                identity.IDENTITY_ID,
                provider=ref.provider,
                external_id=ref.external_id,
                media_type=media_type.value,
                scope=ref.scope,
                link_method="scrape",
                link_confidence=1.0,
                reviewed=False,
                is_primary=ref is anchor,
            )
        return identity

    def _source_tier_rank(self, provider_key: str) -> int:
        provider = self._registry.get_provider(provider_key)
        if provider is None:
            return 99
        order = {"api": 0, "html": 1, "scraping": 2}
        tiers = provider.descriptor.source_tiers or ()
        return min((order.get(str(tier), 99) for tier in tiers), default=99)

    def _link_parent_identity(
        self,
        identity: Any,
        refs: list[ProviderRef],
        media_type: ProviderMediaType,
        season: int,
        title: str | None,
        year: str | None,
    ) -> None:
        if media_type not in {ProviderMediaType.SERIES, ProviderMediaType.ANIME} or season <= 0:
            return
        # 父身份由真实 provider ref 建立，不强制依赖 TMDB。
        parent_ref = next(
            (
                ref
                for ref in refs
                if ref.scope == "default" and ref.provider and ref.external_id and ref.provider != "content_id"
            ),
            None,
        )
        if parent_ref is None:
            return
        parent = self._identity_repo.find_by_ref(
            parent_ref.provider,
            parent_ref.external_id,
            scope="default",
            media_type=parent_ref.media_type.value if parent_ref.media_type else media_type.value,
        )
        if parent is None:
            parent = self._identity_repo.ensure_identity(
                media_type=media_type.value,
                content_profile=getattr(identity, "CONTENT_PROFILE", "default"),
                title=title,
                year=year,
            )
            self._identity_repo.upsert_ref(
                parent.IDENTITY_ID,
                provider=parent_ref.provider,
                external_id=parent_ref.external_id,
                media_type=parent_ref.media_type.value if parent_ref.media_type else media_type.value,
                scope="default",
                link_method="parent",
                link_confidence=0.9,
                reviewed=False,
                is_primary=True,
            )
        if parent.IDENTITY_ID != identity.IDENTITY_ID:
            self._identity_repo.set_parent(identity.IDENTITY_ID, parent.IDENTITY_ID, season)

    def _load_locked_fields(self, identity_id: str, *, user_id: int | None = None) -> dict[str, FieldValue]:
        locked: dict[str, FieldValue] = {}
        rows = list(self._identity_repo.get_overrides(identity_id, user_id=None))
        if user_id is not None:
            rows.extend(self._identity_repo.get_overrides(identity_id, user_id=user_id))
        for row in rows:
            if not row.LOCKED:
                continue
            locked[row.FIELD_NAME] = FieldValue(
                value=row.VALUE,
                provider=row.PROVIDER or "manual",
                external_id=row.EXTERNAL_ID or "",
                locale=row.LOCALE,
                locked=True,
            )
        return locked

    def _persist_snapshot(
        self,
        identity,
        metadata: MediaMetadata,
        policy_key: str,
        refs: list[ProviderRef],
        *,
        scope: str = "default",
    ) -> None:
        latest = self._identity_repo.latest_snapshot(identity.IDENTITY_ID, policy_key=policy_key, scope=scope)
        self._preserve_existing_episodes(metadata, latest)
        if latest is not None and latest.SNAPSHOT_HASH == metadata.snapshot_hash:
            return
        self._link_person_credits(metadata)
        conflicts = len(metadata.extra.get("conflicts") or [])
        record_snapshot(conflicts=conflicts)
        record_event("metadata.snapshot.created", identity_id=identity.IDENTITY_ID, conflicts=conflicts)
        self._identity_repo.save_snapshot(
            identity.IDENTITY_ID,
            policy_key=policy_key,
            content_profile=metadata.content_profile,
            scope=scope,
            snapshot_hash=metadata.snapshot_hash,
            payload=metadata.model_dump(mode="json"),
            providers=sorted({ref.provider for ref in (*refs, *metadata.refs)}),
        )

    @staticmethod
    def _preserve_existing_episodes(metadata: MediaMetadata, latest) -> None:
        """分集抓取失败返回空列表时，保留上一份有效快照中的分集，避免覆盖。"""
        if metadata.episodes or latest is None:
            return
        try:
            previous = MediaMetadata.model_validate_json(latest.PAYLOAD)
        except Exception as exc:  # noqa: BLE001 - 旧快照不可解析时按新快照处理
            log.debug(f"[Metadata]忽略无法解析的历史快照 {getattr(latest, 'IDENTITY_ID', '')}: {exc}")
            return
        if not previous.episodes:
            return
        metadata.episodes = list(previous.episodes)
        metadata.snapshot_hash = compute_snapshot_hash(metadata)
        log.info(f"[Metadata]保留已有分集快照 {metadata.identity_id}: {len(metadata.episodes)} 集")

    def _link_person_credits(self, metadata: MediaMetadata) -> None:
        """把 provider credits 写入人员实体；失败不影响作品快照."""
        if self._person_repo is None:
            return
        for credit in metadata.credits:
            provider = str(credit.provider or "").strip()
            external_id = str(credit.external_id or "").strip()
            if not provider or not external_id or not credit.name:
                continue
            try:
                person = self._person_repo.find_by_ref(provider, external_id)
                if person is None:
                    person = self._person_repo.ensure_person(
                        name=credit.name,
                        images=[credit.image_url] if credit.image_url else [],
                    )
                    self._person_repo.upsert_ref(
                        person.PERSON_ID,
                        provider=provider,
                        external_id=external_id,
                    )
                credit.person_id = person.PERSON_ID
            except Exception as exc:  # noqa: BLE001 - 人员失败不阻断作品
                log.debug(f"[Metadata]人员身份写入失败 {provider}:{external_id}: {exc}")

    def list_overrides(self, identity_id: str, *, user_id: int | None = None) -> list[dict[str, Any]]:
        rows = list(self._identity_repo.get_overrides(identity_id, user_id=None))
        if user_id is not None:
            rows.extend(self._identity_repo.get_overrides(identity_id, user_id=user_id))
        return [row.as_dict() for row in rows]

    def set_override(
        self,
        identity_id: str,
        *,
        field_name: str,
        value: str,
        user_id: int | None = None,
        locked: bool = True,
    ) -> dict[str, Any]:
        row = self._identity_repo.upsert_override(
            identity_id,
            field_name=field_name,
            value=value,
            user_id=user_id,
            locked=locked,
        )
        return row.as_dict()

    def merge_identity(self, source_id: str, target_id: str) -> bool:
        return self._identity_repo.merge_identity(source_id, target_id)

    def person_detail(self, person_id: str) -> dict[str, Any] | None:
        person = self._person_repo.get_person(person_id)
        if person is None:
            return None
        data = self._person_repo.decode_person(person)
        refs = self._person_repo.get_refs(person_id)
        data["refs"] = [ref.as_dict() for ref in refs]
        tmdb_ref = next((ref for ref in refs if ref.PROVIDER == "tmdb"), None)
        if tmdb_ref is not None and self._media_service is not None:
            try:
                data["works"] = self._media_service.get_person_medias(tmdb_ref.EXTERNAL_ID)
            except Exception as exc:  # noqa: BLE001 - 作品聚合失败不影响人员详情
                log.debug(f"[Metadata]人员作品获取失败 {person_id}: {exc}")
                data["works"] = []
        else:
            data["works"] = []
        return data

    def pending_links(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [
            {
                "identity_id": ref.IDENTITY_ID,
                "provider": ref.PROVIDER,
                "external_id": ref.EXTERNAL_ID,
                "link_method": ref.LINK_METHOD,
                "link_confidence": ref.LINK_CONFIDENCE,
                "reviewed": bool(ref.REVIEWED),
            }
            for ref in self._identity_repo.list_pending_links(limit=limit)
        ]

    def review_link(
        self,
        identity_id: str,
        *,
        provider: str,
        external_id: str,
        approve: bool,
        confidence: float = 1.0,
        scope: str = "default",
    ) -> dict[str, Any] | None:
        ref = self._identity_repo.review_link(
            identity_id,
            provider=provider,
            external_id=external_id,
            approve=approve,
            confidence=confidence,
            scope=scope,
        )
        if ref is None:
            return None
        return {"provider": ref.PROVIDER, "external_id": ref.EXTERNAL_ID, "reviewed": bool(ref.REVIEWED)}

    def identity_detail(
        self,
        identity_id: str,
        *,
        allow_private: bool = False,
    ) -> dict[str, Any] | None:
        identity = self._identity_repo.get_identity(identity_id)
        if identity is None:
            return None
        if identity.CONTENT_PROFILE not in ("", "default") and not allow_private:
            return None
        refs = self._identity_repo.list_refs(identity_id)
        snapshot = self._identity_repo.latest_snapshot(identity_id)
        conflicts: list[Any] = []
        if snapshot is not None:
            try:
                metadata = MediaMetadata.model_validate_json(snapshot.PAYLOAD)
                conflicts = metadata.extra.get("conflicts") or []
            except Exception:  # noqa: BLE001
                conflicts = []
        return {
            "identity": identity.as_dict(),
            "refs": [ref.as_dict() for ref in refs],
            "latest_snapshot": {
                "policy_key": snapshot.POLICY_KEY,
                "snapshot_hash": snapshot.SNAPSHOT_HASH,
                "created_at": snapshot.CREATED_AT.isoformat(),
            }
            if snapshot is not None
            else None,
            "conflicts": conflicts,
        }

    def latest_snapshot_for_media(self, media_info: Any) -> MediaMetadata | None:
        """只读快照，供重命名/整理消费；不发起网络请求."""
        media_type = getattr(media_info, "type", None) or ProviderMediaType.UNKNOWN
        anchor_provider = str(getattr(media_info, "anchor_provider", "") or "")
        anchor_external = str(getattr(media_info, "anchor_external_id", "") or "")
        ref = None
        if anchor_provider and anchor_external:
            ref = ProviderRef(
                provider=anchor_provider,
                external_id=anchor_external,
                media_type=media_type,
            )
        if ref is None:
            ref = parse_legacy_ref(str(getattr(media_info, "tmdb_id", "") or ""), media_type)
        if ref is None:
            return None
        identity = self._identity_repo.find_by_ref(
            ref.provider,
            ref.external_id,
            scope=ref.scope,
            media_type=ref.media_type.value if ref.media_type else None,
        )
        if identity is None:
            profile = str(getattr(media_info, "content_profile", "") or "")
            if profile and profile != "default":
                identity = self._identity_repo.find_by_ref(profile, ref.external_id)
        if identity is None:
            return None
        scope = "default"
        if media_type in {ProviderMediaType.SERIES, ProviderMediaType.ANIME}:
            try:
                season = int(getattr(media_info, "get_season_seq", lambda: 0)() or 0)
            except TypeError, ValueError:
                season = 0
            if season:
                scope = f"season={season}"
        snapshot = self._identity_repo.latest_snapshot(identity.IDENTITY_ID, scope=scope)
        if snapshot is None:
            return None
        try:
            return MediaMetadata.model_validate_json(snapshot.PAYLOAD)
        except Exception as exc:  # noqa: BLE001 - 旧快照不兼容时回退旧路径
            log.debug(f"[Metadata]读取快照失败: {exc}")
            return None

    def search(
        self,
        *,
        query: str,
        provider: str | None = None,
        media_type: ProviderMediaType | None = None,
        content_profile: str = "default",
        limit: int = 20,
        allow_private: bool = False,
        permissions: set[str] | None = None,
        wait_timeout: float | None = None,
        strict_provider: bool = False,
    ) -> list[dict[str, Any]]:
        self._ensure_builtin()
        if not query.strip():
            return []
        perm_key = ",".join(sorted(permissions or ()))
        cache_key = (
            f"{provider or 'all'}:{query.strip()}:{media_type.value if media_type else 'auto'}:"
            f"{content_profile}:{limit}:{int(allow_private)}:{perm_key}:{int(strict_provider)}"
        )
        cached = self._search_cache.get(cache_key)
        if isinstance(cached, list):
            return cached
        providers = self._registry.list_providers(capability=ProviderCapability.SEARCH)
        if provider:
            providers = [item for item in providers if item.descriptor.provider_key == provider]
        selected = []
        for item in providers:
            descriptor = item.descriptor
            if descriptor.visibility == "private":
                required = descriptor.required_permission or "metadata:private:view"
                if not allow_private:
                    continue
                # 超级管理员的权限集为空表示不受细粒度权限限制；
                # 只有显式携带权限集时才继续检查 provider 专属权限。
                if permissions is not None and "*" not in permissions and required not in permissions:
                    continue
                # 普通搜索默认不拉取垂类私有源；只有请求画像匹配
                # 或显式指定 provider 时才启用，避免普通搜索被浏览器抓取拖慢。
                if not provider:
                    profiles = {
                        str(value).strip().lower()
                        for value in getattr(descriptor, "content_profiles", ()) or ()
                        if str(value).strip()
                    }
                    if profiles and content_profile.strip().lower() not in profiles:
                        continue
            selected.append(item)

        def search_one(item: Any) -> list[dict[str, Any]]:
            descriptor = item.descriptor
            runtime = self._orchestrator.runtime_for(descriptor)
            try:
                runtime.acquire()
                results = item.search(
                    SearchQuery(
                        query=query,
                        media_type=media_type,
                        content_profile=content_profile,
                        limit=limit,
                    ),
                    None,
                )
            except (ProviderRateLimited, ProviderUnavailable) as exc:
                # 限流/熔断不是 provider 健康失败，不能继续累计熔断计数。
                log.warn(f"[Metadata]搜索暂时跳过 {descriptor.provider_key}: {exc}")
                return []
            except ProviderError as exc:
                runtime.record_failure()
                log.warn(f"[Metadata]搜索失败 {descriptor.provider_key}: {exc}")
                return []
            except Exception as exc:  # noqa: BLE001 - 单源搜索失败不影响其他源
                runtime.record_failure()
                log.warn(f"[Metadata]搜索失败 {descriptor.provider_key}: {exc}")
                return []
            runtime.record_success()
            payloads = []
            for hit in results or []:
                payload = hit.model_dump(mode="json")
                if payload.get("poster"):
                    payload["poster"] = transform_display_image(
                        str(payload.get("content_profile") or content_profile),
                        str(payload["poster"]),
                    )
                payloads.append(payload)
            return payloads

        if not selected:
            return []
        hits: list[dict[str, Any]] = []
        # 单 provider 也不能无限等：外部元数据源遇到 Cloudflare/SSL 抖动时
        # 会重试到 120s。用独立 daemon 线程硬超时，避免卡死线程长期占用搜索线程池。
        effective_timeout = wait_timeout or (25.0 if len(selected) == 1 else 15.0)
        tasks = {item.descriptor.provider_key: (lambda item=item: search_one(item)) for item in selected}
        provider_timeouts = {
            item.descriptor.provider_key: min(
                effective_timeout,
                float(getattr(item.descriptor, "timeout_seconds", effective_timeout) or effective_timeout),
            )
            for item in selected
        }
        payload_map, timed_out = run_parallel_with_timeout(
            tasks,
            effective_timeout,
            timeouts=provider_timeouts,
        )
        for provider_key, payloads in payload_map.items():
            hits.extend(payloads)
        for provider_key in timed_out:
            log.warn(f"[Metadata]搜索超时，忽略 provider: {provider_key}")
        hits.sort(key=lambda item: float(item.get("score") or 0), reverse=True)
        deduped: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for hit in hits:
            ref = hit.get("ref") or {}
            provider = str(ref.get("provider") or hit.get("provider") or "")
            external_id = str(ref.get("external_id") or hit.get("external_id") or "")
            media_type_key = str(hit.get("media_type") or "")
            key = (provider, external_id, media_type_key)
            if provider and external_id:
                if key in seen:
                    continue
                seen.add(key)
            deduped.append(hit)
        result = deduped[:limit]
        # 单源番号搜索可能被 JavDB 登录页/Cloudflare 拦住；垂类画像回退到全聚合源，
        # 让 DMM/Madonna 等有公开详情的来源仍能给出精确番号命中。
        if (
            not result
            and provider
            and not strict_provider
            and content_profile.strip().lower() not in {"", "default", "anime", "movie", "tv", "series"}
        ):
            return self.search(
                query=query,
                media_type=media_type,
                content_profile=content_profile,
                limit=limit,
                allow_private=allow_private,
                permissions=permissions,
                wait_timeout=wait_timeout,
                provider=None,
            )
        self._search_cache.set(cache_key, result, ttl=60 if result else 20)
        return result

    def compose_for_ref(
        self,
        provider: str,
        external_id: str,
        *,
        media_type: ProviderMediaType = ProviderMediaType.UNKNOWN,
        content_profile: str = "default",
        include_tmdb: bool = True,
        max_age_seconds: int = 300,
        user_id: int | None = None,
        refs: list[ProviderRef] | None = None,
        allow_private: bool = False,
        permissions: set[str] | None = None,
        with_episodes: bool = True,
    ) -> dict[str, Any] | None:
        """按外部锚点合成快照；显式 refs 时保留聚合来源上下文."""
        if refs:
            self._check_visibility(refs, allow_private=allow_private, permissions=permissions)
        identity = self._identity_repo.find_by_ref(
            provider,
            str(external_id),
            media_type=media_type.value if media_type != ProviderMediaType.UNKNOWN else None,
        )
        tmdb_id = ""
        season = 0
        if identity is not None:
            for ref in self._identity_repo.list_refs(identity.IDENTITY_ID):
                if ref.PROVIDER == "tmdb" and str(ref.EXTERNAL_ID or "").isdigit():
                    if include_tmdb:
                        tmdb_id = str(ref.EXTERNAL_ID)
                    if ref.SCOPE.startswith("season="):
                        try:
                            season = int(ref.SCOPE.split("=", 1)[1])
                        except ValueError:
                            season = 0
                    if include_tmdb or season:
                        break
        scope = f"season={season}" if season else "default"
        if not refs and identity is not None and max_age_seconds > 0 and user_id is None:
            cached = self._identity_repo.latest_snapshot(identity.IDENTITY_ID, scope=scope)
            if cached is not None and datetime.now() - cached.CREATED_AT <= timedelta(seconds=max_age_seconds):
                try:
                    return MediaMetadata.model_validate_json(cached.PAYLOAD).model_dump(mode="json")
                except Exception as exc:  # noqa: BLE001
                    log.debug(f"[Metadata]忽略详情旧快照: {exc}")

        media_info = MediaSubject(
            media_type=media_type,
            tmdb_id=tmdb_id,
            content_profile=content_profile,
            anchor_provider=provider,
            anchor_external_id=str(external_id),
            begin_season=season or None,
        )
        snapshot = self.compose_for_media(
            media_info,
            content_profile=content_profile,
            with_episodes=with_episodes,
            user_id=user_id,
            refs_override=refs,
        )
        if snapshot is None:
            return None
        data = snapshot.model_dump(mode="json")
        data.setdefault("extra", {})["douban.season"] = season
        return data

    @staticmethod
    def _episode_count_from_record(record: dict[str, Any] | None, season: int) -> int:
        if not isinstance(record, dict):
            return 0
        seasons = record.get("seasons")
        if isinstance(seasons, list):
            for item in seasons:
                if not isinstance(item, dict):
                    continue
                if int(item.get("season_number") or 0) != int(season):
                    continue
                count = item.get("episode_count")
                if str(count or "").isdigit() and int(str(count)) > 0:
                    return int(str(count))
        raw_extra = record.get("extra")
        extra: dict[str, Any] = raw_extra if isinstance(raw_extra, dict) else {}
        for key in ("episodes_count", "total_episodes", "episode_count"):
            value = record.get(key) or extra.get(key)
            if str(value or "").isdigit() and int(str(value)) > 0:
                return int(str(value))
        for key, value in extra.items():
            if str(key).endswith(".eps") or str(key).endswith(".episodes_count"):
                if str(value or "").isdigit() and int(str(value)) > 0:
                    return int(str(value))
        return 0

    def resolve_season_episode_count(
        self,
        *,
        provider: str,
        external_id: str,
        title: str,
        year: str | None = None,
        media_type: ProviderMediaType = ProviderMediaType.SERIES,
        season: int = 1,
        content_profile: str = "default",
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> int:
        """按来源优先级从可用 provider 解析指定季集数，不在 API 层硬编码来源."""
        self._ensure_builtin()
        source_record = None
        try:
            source_record = self.lookup(
                provider,
                external_id,
                media_type=media_type,
                allow_private=allow_private,
                permissions=permissions,
            )
        except Exception:  # noqa: BLE001 - 来源详情失败继续用其他 provider
            source_record = None
        count = self._episode_count_from_record(source_record, season)
        if count:
            return count

        # 豆瓣 API 的 episodes_count 对分季条目经常为 0，但网页分集页可用；
        # 来源 provider 明确时优先取它的 HTML 分集数量，再回退其他 provider。
        if provider and external_id:
            try:
                episodes = self.episodes(
                    provider,
                    external_id,
                    season,
                    allow_private=allow_private,
                    permissions=permissions,
                )
            except Exception:  # noqa: BLE001 - HTML 分集失败继续其他 provider
                episodes = []
            if episodes:
                return len(episodes)

        query = str(title or "").strip()
        if not query:
            return 0
        candidates = self._registry.list_providers(
            capability=ProviderCapability.SEARCH,
            content_profile=content_profile if content_profile != "default" else None,
            media_type=media_type,
        )
        candidates.sort(key=lambda item: int(getattr(item.descriptor, "default_priority", 100)))
        for item in candidates:
            key = str(item.descriptor.provider_key)
            if key == provider:
                continue
            if item.descriptor.visibility == "private":
                required = item.descriptor.required_permission or "metadata:private:view"
                if not allow_private:
                    continue
                # 超级管理员的权限集为空表示不受细粒度权限限制；
                # 只有显式携带权限集时才继续检查 provider 专属权限。
                if permissions is not None and "*" not in permissions and required not in permissions:
                    continue
            hits = []
            try:
                hits = run_with_timeout(
                    lambda key=key: self.search(
                        query=query,
                        provider=key,
                        media_type=media_type,
                        content_profile=content_profile,
                        limit=5,
                        allow_private=allow_private,
                        permissions=permissions,
                        wait_timeout=5,
                    ),
                    6.0,
                    name=f"episode-count-search-{key}",
                )
            except Exception:  # noqa: BLE001
                continue
            for hit in hits or []:
                hit_title = str(hit.get("title") or "")
                parsed_hit = StringUtils.get_keyword_from_string(hit_title) if hit_title else None
                hit_season = parsed_hit[2] if parsed_hit else None
                if season > 1 and hit_season and int(hit_season) != int(season):
                    continue
                ref = hit.get("ref") or {}
                external = str(ref.get("external_id") or "")
                if not external:
                    continue
                try:
                    record = run_with_timeout(
                        lambda external=external, key=key: self.lookup(
                            key,
                            external,
                            media_type=media_type,
                            allow_private=allow_private,
                            permissions=permissions,
                        ),
                        6.0,
                        name=f"episode-count-lookup-{key}",
                    )
                except Exception:  # noqa: BLE001
                    continue
                count = self._episode_count_from_record(record, season)
                if count:
                    return count
        return 0

    def similar_for_ref(
        self,
        provider: str,
        external_id: str,
        *,
        media_type: ProviderMediaType = ProviderMediaType.MOVIE,
        title: str | None = None,
        content_profile: str = "default",
        limit: int = 12,
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """同源相似结果：不依赖 TMDB 的豆瓣/Bangumi 详情也能展示卡片."""
        query = str(title or "").strip()
        if not query:
            record = self.lookup(
                provider,
                external_id,
                media_type=media_type,
                allow_private=allow_private,
                permissions=permissions,
            )
            query = str((record or {}).get("title") or "").strip()
        if not query:
            return []
        hits = self.search(
            query=query,
            provider=provider,
            media_type=media_type,
            content_profile=content_profile,
            limit=max(limit + 2, 14),
            allow_private=allow_private,
            permissions=permissions,
        )
        result = []
        for hit in hits:
            hit_external = str(hit.get("external_id") or hit.get("id") or "")
            if not hit_external or hit_external == str(external_id):
                continue
            item_type = hit.get("media_type") or media_type.value
            result.append(
                {
                    "id": hit_external,
                    "mediaid": (
                        f"DB:{hit_external}"
                        if provider == "douban"
                        else f"BG:{hit_external}"
                        if provider == "bangumi"
                        else hit_external
                    ),
                    "tmdbid": "",
                    "provider": provider,
                    "anchor_provider": provider,
                    "anchor_external_id": hit_external,
                    "title": hit.get("title") or "",
                    "year": hit.get("year") or "",
                    "type": item_type,
                    "image": hit.get("poster") or "",
                    "poster": hit.get("poster") or "",
                    "link": self._registry.provider_detail_url(provider, hit_external, media_type),
                    "fav": "0",
                }
            )
            if len(result) >= limit:
                break
        return result

    def episodes(
        self,
        provider: str,
        external_id: str,
        season: int = 1,
        *,
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> list[dict]:
        """获取非 TMDB 来源的分集（含播出日期），供订阅日历使用."""
        self._ensure_builtin()
        perm_key = ",".join(sorted(permissions or ()))
        cache_key = f"{provider}:{external_id}:{int(season or 1)}:{int(allow_private)}:{perm_key}"
        cached = self._episodes_cache.get(cache_key)
        if isinstance(cached, list):
            return cached
        target = self._registry.get_provider(provider)
        if target is None:
            return []
        ref = ProviderRef(
            provider=provider,
            external_id=str(external_id),
            media_type=(
                target.descriptor.default_provider_media_type
                if target.descriptor.default_provider_media_type is not None
                else ProviderMediaType.SERIES
            ),
            scope="default",
        )
        self._check_visibility([ref], allow_private=allow_private, permissions=permissions)
        runtime = self._orchestrator.runtime_for(target.descriptor)
        try:
            runtime.acquire()
            records = target.episodes(ref, int(season or 1), None)
        except (ProviderRateLimited, ProviderUnavailable) as exc:
            # 限流/熔断属于暂时状态，不应把分集请求的排队失败算成 provider 故障。
            log.warn(f"[Metadata]分集暂时跳过 {provider}:{external_id}: {exc}")
            return []
        except Exception as exc:  # noqa: BLE001 - 单个来源分集失败不阻断日历
            try:
                runtime.record_failure()
            except Exception:  # noqa: BLE001, S110 - 运行时状态失败忽略
                pass
            log.warn(f"[Metadata]分集获取失败 {provider}:{external_id}: {exc}")
            return []
        runtime.record_success()
        result = [record.model_dump(mode="json") for record in records]
        self._episodes_cache.set(cache_key, result, ttl=300 if result else 60)
        return result

    def lookup(
        self,
        provider: str,
        external_id: str,
        *,
        media_type: ProviderMediaType | None = None,
        scope: str = "default",
        allow_private: bool = False,
        content_profile: str | None = None,
        permissions: set[str] | None = None,
    ) -> dict[str, Any] | None:
        self._ensure_builtin()
        if provider == "tmdb" and media_type is None:
            # TMDB movie/tv 是两套独立 ID 空间，缺类型不能猜测。
            log.warn(f"[Metadata]拒绝缺少 media_type 的 TMDB 查询: {external_id}")
            return None
        ref = ProviderRef(provider=provider, external_id=str(external_id), media_type=media_type, scope=scope)
        self._check_visibility([ref], allow_private=allow_private, permissions=permissions)
        target = self._registry.get_provider(provider)
        if target is None:
            return None
        type_key = media_type.value if media_type else "auto"
        version = self._detail_cache_version()
        cache_key = f"v{version}:{provider}:{external_id}:{scope}:{type_key}"
        cached = self._detail_cache.get(cache_key)
        if isinstance(cached, dict):
            identity = self._identity_repo.find_by_ref(
                provider,
                str(external_id),
                scope=scope,
                media_type=media_type.value if media_type else None,
            )
            if identity is not None:
                aliases = select_aliases(
                    cached.get("title"),
                    cached.get("original_title"),
                    cached.get("aliases"),
                    countries=cached.get("countries"),
                    original_language=cached.get("original_language"),
                )
                if aliases:
                    self._identity_repo.replace_aliases(identity.IDENTITY_ID, aliases)
            return cached
        key = f"{provider}:{external_id}:{scope}:{type_key}"
        with self._inflight_lock:
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = Future()
                self._inflight[key] = future
        if not owner:
            # 后续请求等待同一次抓取，不再各自开浏览器。
            try:
                return future.result(timeout=25)
            except Exception:  # noqa: BLE001 - 原请求失败时返回缺失
                return None
        runtime = self._orchestrator.runtime_for(target.descriptor)
        try:
            runtime.acquire()
            record = run_with_timeout(
                lambda: target.detail(ref, None),
                METADATA_DETAIL_TIMEOUT,
                name=f"metadata-detail-{provider}",
            )
            runtime.record_success()
            data = record.model_dump(mode="json") if record is not None else None
            if isinstance(data, dict) and self._has_detail_payload(data):
                self._detail_cache.set(cache_key, data, ttl=600)
                identity = self._identity_repo.find_by_ref(
                    provider,
                    str(external_id),
                    scope=scope,
                    media_type=media_type.value if media_type else None,
                )
                if identity is not None:
                    aliases = select_aliases(
                        data.get("title"),
                        data.get("original_title"),
                        data.get("aliases"),
                        countries=data.get("countries"),
                        original_language=data.get("original_language"),
                    )
                    if aliases:
                        self._identity_repo.replace_aliases(identity.IDENTITY_ID, aliases)
            else:
                self._detail_cache.delete(cache_key)
            future.set_result(data)
            return data
        except ProviderError:
            runtime.record_failure()
            future.set_exception(ProviderError(provider, "详情获取失败"))
            raise
        except Exception as exc:
            runtime.record_failure()
            # 插件可能抛自己的 FetchError；统一包装为 ProviderError，避免冒成 500。
            error = ProviderError(provider, str(exc))
            future.set_exception(error)
            raise error from exc
        finally:
            with self._inflight_lock:
                if self._inflight.get(key) is future:
                    self._inflight.pop(key, None)

    def _detail_cache_version(self) -> int:
        with self._detail_version_lock:
            raw = self._detail_cache.get("__version__")
            try:
                version = int(str(raw)) if raw is not None else DETAIL_CACHE_VERSION
            except TypeError, ValueError:
                version = DETAIL_CACHE_VERSION
            if version < DETAIL_CACHE_VERSION:
                version = DETAIL_CACHE_VERSION
                self._detail_cache.set("__version__", version)
            return version

    def bump_detail_cache_version(self) -> int:
        """插件配置/优先级/版本变更时递增，旧详情缓存立即失效."""
        with self._detail_version_lock:
            raw = self._detail_cache.get("__version__")
            try:
                current = int(str(raw)) if raw is not None else DETAIL_CACHE_VERSION
            except TypeError, ValueError:
                current = DETAIL_CACHE_VERSION
            version = current + 1
            self._detail_cache.set("__version__", version)
            return version

    @staticmethod
    def _has_detail_payload(data: dict[str, Any]) -> bool:
        """只有包含实际元数据的结果才进入缓存，避免缓存空详情."""
        return bool(
            data.get("overview")
            or data.get("genres")
            or data.get("credits")
            or (data.get("images") or {}).get("poster")
        )

    def find_identity_id(
        self,
        provider: str,
        external_id: str,
        *,
        scope: str = "default",
        media_type: str | None = None,
    ) -> str | None:
        """按 ref 查询已有身份，供网关填充 envelope，不触发 provider 请求."""
        identity = self._identity_repo.find_by_ref(
            provider,
            str(external_id),
            scope=scope,
            media_type=media_type,
        )
        return identity.IDENTITY_ID if identity is not None else None

    def latest_snapshot_record(
        self,
        identity_id: str,
        *,
        policy_key: str | None = None,
        scope: str | None = None,
    ) -> Any:
        return self._identity_repo.latest_snapshot(identity_id, policy_key=policy_key, scope=scope)

    def provider_descriptor(self, provider_key: str) -> Any:
        self._ensure_builtin()
        provider = self._registry.get_provider(provider_key)
        return getattr(provider, "descriptor", None)

    def cached_details(
        self,
        provider: str,
        external_id: str | int | None,
        *,
        media_type: ProviderMediaType | str | None = None,
        extra: str = "",
        extras: tuple[str, ...] | None = None,
        scope: str = "default",
    ) -> Any | None:
        """只读 provider 详情缓存，不发起网络请求."""
        if external_id in (None, ""):
            return None
        type_key = getattr(media_type, "value", str(media_type or "auto"))
        own_key = f"v{self._detail_cache_version()}:{provider}:{external_id}:{scope}:{type_key}"
        own_cached = self._detail_cache.get(own_key)
        if own_cached is not None:
            return own_cached
        try:
            cache = MetadataCache()
        except Exception as exc:  # noqa: BLE001 - 缓存不可用不影响主流程
            log.debug(f"[Metadata]详情缓存不可用: {exc}")
            return None
        candidates = extras if extras is not None else (extra,)
        for candidate in candidates:
            try:
                info = cache.get_detail(
                    provider,
                    str(external_id),
                    media_type or ProviderMediaType.UNKNOWN,
                    extra=candidate,
                    scope=scope,
                )
            except Exception as exc:  # noqa: BLE001
                log.debug(f"[Metadata]读取详情缓存失败 {provider}:{external_id}: {exc}")
                return None
            if info is not None:
                return info
        return None

    def list_providers(
        self,
        *,
        allow_private: bool = False,
        permissions: set[str] | None = None,
        probe_health: bool = True,
        provider_key: str | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_builtin()
        runtime = {item["provider"]: item for item in self._orchestrator.runtime_snapshot()}
        visible = []
        for provider in self._registry.list_providers():
            descriptor = provider.descriptor
            if provider_key and descriptor.provider_key != provider_key:
                continue
            if descriptor.visibility == "private":
                required = descriptor.required_permission or "metadata:private:view"
                if not allow_private:
                    continue
                # 超级管理员的权限集为空表示不受细粒度权限限制；
                # 只有显式携带权限集时才继续检查 provider 专属权限。
                if permissions is not None and "*" not in permissions and required not in permissions:
                    continue
            visible.append(provider)
        # 内置 provider 置顶，插件保持注册顺序；来源由注册表动态判定
        visible.sort(key=lambda item: 0 if self._registry.is_builtin_provider(item.descriptor.provider_key) else 1)

        def probe(provider):
            try:
                return provider.health(None).model_dump(mode="json")
            except Exception as exc:  # noqa: BLE001 - 健康检查失败不阻断列表
                return {
                    "provider": provider.descriptor.provider_key,
                    "ok": False,
                    "message": str(exc),
                }

        if probe_health:
            tasks = {
                provider.descriptor.provider_key: (lambda provider=provider: probe(provider)) for provider in visible
            }
            health_map, timed_out = run_parallel_with_timeout(tasks, 10.0)
            healths = []
            for provider in visible:
                key = provider.descriptor.provider_key
                healths.append(
                    health_map.get(
                        key,
                        {
                            "provider": key,
                            "ok": False,
                            "message": "健康检查超时" if key in timed_out else "健康检查失败",
                        },
                    )
                )
        else:
            healths = [{} for _ in visible]

        result = []
        for provider, health in zip(visible, healths):
            descriptor = provider.descriptor
            result.append(
                {
                    "provider": descriptor.provider_key,
                    "name": descriptor.display_name,
                    "capabilities": sorted(str(item) for item in descriptor.capabilities),
                    "provider_media_types": sorted(item.value for item in descriptor.provider_media_types),
                    "media_kinds": sorted(item.value for item in descriptor.media_kinds),
                    "content_profiles": sorted(descriptor.content_profiles),
                    "ref_prefixes": sorted(descriptor.ref_prefixes),
                    "search_patterns": list(descriptor.search_patterns),
                    "search_priority": descriptor.search_priority,
                    "visibility": descriptor.visibility,
                    "required_permission": descriptor.required_permission,
                    "source_tiers": sorted(str(item) for item in descriptor.source_tiers),
                    "health": health,
                    "runtime": runtime.get(descriptor.provider_key),
                }
            )
        return result

    def metrics(self) -> dict[str, Any]:
        return metrics_snapshot()

    def clear_cache(self) -> None:
        self._orchestrator.clear_cache()
        self._search_cache.clear()
        self._episodes_cache.clear()

    def save_snapshot(self, identity_id: str, metadata: MediaMetadata, policy_key: str) -> None:
        """保存合成快照（调用方负责 identity 已存在）."""
        latest = self._identity_repo.latest_snapshot(
            identity_id,
            policy_key=policy_key,
            scope=metadata.scope or "default",
        )
        self._preserve_existing_episodes(metadata, latest)
        providers = sorted({ref.provider for ref in metadata.refs})
        self._identity_repo.save_snapshot(
            identity_id,
            policy_key=policy_key,
            content_profile=metadata.content_profile,
            scope=metadata.scope,
            snapshot_hash=metadata.snapshot_hash,
            payload=metadata.model_dump(mode="json"),
            providers=providers,
        )

    def get_policy(
        self,
        policy: str | None,
        *,
        anchor_provider: str | None = None,
        content_profile: str | None = None,
    ) -> MetadataPolicy:
        try:
            return resolve_policy(
                policy,
                anchor_provider=anchor_provider,
                content_profile=content_profile,
                profile_policies=self._profile_policies(),
                system_default=self.system_default_policy,
            )
        except ValueError as exc:
            if policy or (anchor_provider and anchor_provider not in {"content_id", "local", "preview"}):
                raise
            profile = str(content_profile or "").strip() or "default"
            log.warn(f"[Metadata]画像 {profile} 的元数据策略无效，回退全局默认: {exc}")
            return resolve_policy(None, system_default=self.system_default_policy)

    def resolve_subscription_policy(self, subscription: Any) -> MetadataPolicy:
        """订阅读路径策略解析：显式设置 > 锚点来源默认 > 画像策略 > 系统默认."""
        policy = getattr(subscription, "metadata_policy", None) or getattr(subscription, "METADATA_POLICY", None)
        anchor = getattr(subscription, "anchor_provider", None) or getattr(subscription, "ANCHOR_PROVIDER", None)
        profile = getattr(subscription, "content_profile", None) or getattr(subscription, "CONTENT_PROFILE", None)
        return self.get_policy(policy, anchor_provider=anchor, content_profile=profile)

    def _ensure_builtin(self) -> None:
        if self._builtin_ready:
            return
        with self._builtin_lock:
            if self._builtin_ready:
                return
            register_builtin_providers(self._registry)
            self._builtin_ready = True

    def _check_visibility(
        self,
        refs: list[ProviderRef],
        *,
        allow_private: bool,
        permissions: set[str] | None = None,
    ) -> None:
        for ref in refs:
            provider = self._registry.get_provider(ref.provider)
            if provider is None or provider.descriptor.visibility != "private":
                continue
            if not allow_private:
                raise ValidationError(f"无权访问私有来源: {ref.provider}")
            required = getattr(provider.descriptor, "required_permission", "") or "metadata:private:view"
            if permissions is not None and "*" not in permissions and required not in permissions:
                raise ValidationError(f"缺少权限 {required}")
