import re
from collections import Counter

import log
from app.domain.media_types import ProviderMediaType, media_type_registry
from app.domain.media_utils import check_media_exists
from app.domain.season import (
    episode_label,
    parse_season_episode,
    season_label,
    season_number,
)
from app.infrastructure.image_proxy import ImageProxy
from app.media import meta_info
from app.media.metadata.gateway import MetadataContext, MetadataGateway
from app.media.models import MediaInfo
from app.mediaserver.media_server import MediaServer
from app.schemas.media import MediaSearchResultDTO
from app.services.subscribe_service import SubscribeService as Subscribe
from app.utils import StringUtils
from app.utils.json_utils import JsonUtils

_MOVIE = ProviderMediaType.MOVIE.value
_UNKNOWN_RELEASE = "未知"


class SearchResultService:
    """搜索结果聚合：媒体卡片 + 数字季集 + 扁平种子列表 + facet."""

    def __init__(
        self,
        media_server: MediaServer,
        subscribe: Subscribe,
        metadata_gateway: MetadataGateway | None = None,
    ):
        self._media_server = media_server
        self._subscribe = subscribe
        self._metadata_gateway = metadata_gateway

    def _resolve_vote(self, item, rating_cache: dict[tuple[str, str, str], str]) -> str:
        vote = str(getattr(item, "VOTE", "") or "").strip()
        if vote and vote not in {"0", "0.0"}:
            return vote
        provider = str(getattr(item, "ANCHOR_PROVIDER", "") or "")
        external_id = str(getattr(item, "ANCHOR_EXTERNAL_ID", "") or "")
        if not provider or not external_id or self._metadata_gateway is None:
            return vote or "0"
        media_type = ProviderMediaType.from_value(str(getattr(item, "TYPE", "") or ""))
        cache_key = (provider, external_id, media_type.value)
        if cache_key in rating_cache:
            return rating_cache[cache_key]
        try:
            record = (
                self._metadata_gateway.lookup(
                    provider,
                    external_id,
                    media_type=media_type,
                    context=MetadataContext(purpose="search.result", allow_private=True),
                )
                or {}
            )
            ratings = record.get("ratings") or {}
            rating = ratings.get(provider) if hasattr(ratings, "get") else None
            if rating is None and isinstance(ratings, dict) and ratings:
                rating = max(ratings.values())
            resolved = str(round(float(rating), 1)) if rating else "0"
        except Exception as exc:  # noqa: BLE001 - 评分补全失败不影响结果展示
            log.debug(f"[Search]评分补全失败 {provider}:{external_id}: {exc}")
            resolved = vote or "0"
        rating_cache[cache_key] = resolved
        return resolved

    def group_search_results(self, search_results: list) -> MediaSearchResultDTO:
        """按媒体聚合种子；季集为数字，显示字段单独保留."""
        groups: dict[str, dict] = {}
        total = len(search_results)
        rating_cache: dict[tuple[str, str, str], str] = {}
        year_counts: dict[str, Counter[str]] = {}

        for item in search_results:
            restype, respix, reseffect, video_encode = self._parse_res_type(item.RES_TYPE)
            title = str(item.TITLE or "")
            mtype = str(item.TYPE or "")
            parsed_mtype = ProviderMediaType.from_value(mtype)
            media_type = mtype or ProviderMediaType.UNKNOWN.value
            anchor_provider = str(getattr(item, "ANCHOR_PROVIDER", "") or "")
            anchor_external = str(getattr(item, "ANCHOR_EXTERNAL_ID", "") or "")
            if not anchor_provider and item.TMDBID:
                anchor_provider, anchor_external = "tmdb", str(item.TMDBID)
            identity_id = str(getattr(item, "IDENTITY_ID", "") or "")
            identity_key = (
                f"identity:{identity_id}"
                if identity_id
                else (f"anchor:{anchor_provider}:{anchor_external}" if anchor_provider and anchor_external else "")
            )
            group_key = identity_key or (f"{title} ({item.YEAR})" if item.YEAR else title)

            # 旧缓存兼容：TYPE/ES_STRING/集号/发布组缺失时从种子名补解析。
            if (
                not item.TYPE
                or not item.ES_STRING
                or getattr(item, "EPISODE_NUMBER", None) is None
                or not getattr(item, "OTHERINFO", "")
            ) and item.TORRENT_NAME:
                parsed = meta_info(
                    title=item.TORRENT_NAME,
                    subtitle=item.DESCRIPTION or "",
                    use_plugin_profiles=False,
                )
                if parsed is not None:
                    if not item.TYPE:
                        parsed_mtype = parsed.type or ProviderMediaType.UNKNOWN
                        media_type = parsed.type.value if parsed.type is not None else media_type
                    if not item.ES_STRING or getattr(item, "EPISODE_NUMBER", None) is None:
                        item.ES_STRING = parsed.get_season_episode_string() or item.ES_STRING
                    if not getattr(item, "OTHERINFO", ""):
                        item.OTHERINFO = parsed.resource_team or ""
                    if getattr(item, "SEASON_NUMBER", None) is None:
                        item.SEASON_NUMBER = parsed.begin_season or (1 if parsed.begin_episode is not None else None)
                    if getattr(item, "EPISODE_NUMBER", None) is None:
                        item.EPISODE_NUMBER = parsed.begin_episode
                        item.EPISODE_END = parsed.end_episode or parsed.begin_episode
            if parsed_mtype != ProviderMediaType.UNKNOWN:
                media_type = parsed_mtype.value
            if identity_key:
                year_counts.setdefault(group_key, Counter())[str(item.YEAR or "")] += 1

            season_no, ep_start, ep_end = self._season_episode_numbers(item, parsed_mtype)
            season_text = season_label(season_no) if season_no is not None else ""
            episode_text = episode_label(ep_start, ep_end) if ep_start is not None else ""
            if parsed_mtype == ProviderMediaType.MOVIE:
                season_no, ep_start, ep_end = None, None, None
                season_text, episode_text = "", ""

            labels = [label.strip() for label in str(item.NOTE).split("|") if label.strip()]
            releasegroup = str(item.OTHERINFO or _UNKNOWN_RELEASE)
            promo = {
                "value": f"{item.UPLOAD_VOLUME_FACTOR} {item.DOWNLOAD_VOLUME_FACTOR}",
                "name": MediaInfo.get_free_string(item.UPLOAD_VOLUME_FACTOR, item.DOWNLOAD_VOLUME_FACTOR),
            }
            torrent = {
                "id": item.ID,
                "seeders": item.SEEDERS,
                "leechers": getattr(item, "LEECHERS", 0) or 0,
                "enclosure": item.ENCLOSURE,
                "site": item.SITE,
                "torrent_name": item.TORRENT_NAME,
                "description": item.DESCRIPTION,
                "pageurl": item.PAGEURL,
                "uploadvalue": item.UPLOAD_VOLUME_FACTOR,
                "downloadvalue": item.DOWNLOAD_VOLUME_FACTOR,
                "size": StringUtils.str_filesize(item.SIZE),
                "size_bytes": int(item.SIZE or 0),
                "respix": respix,
                "restype": restype,
                "reseffect": reseffect,
                "releasegroup": releasegroup,
                "video_encode": video_encode,
                "labels": labels,
                "season_number": season_no,
                "episode_number": ep_start,
                "episode_end": ep_end,
                "season_label": season_text,
                "episode_label": episode_text,
            }

            group = groups.get(group_key)
            if group is None:
                fav, rssid = 0, None
                if item.TMDBID or anchor_provider:
                    fav, rssid, _ = check_media_exists(
                        media_server=self._media_server,
                        subscribe=self._subscribe,
                        mtype=mtype,
                        title=item.TITLE,
                        year=item.YEAR,
                        mediaid=item.TMDBID,
                        anchor_provider=anchor_provider or None,
                        anchor_external_id=anchor_external or None,
                    )
                poster_url = self._proxy_url(item.POSTER)
                backdrop_url = self._proxy_url(item.IMAGE) or poster_url
                resolved_type = media_type_registry.resolve_for(media_type, getattr(item, "CONTENT_PROFILE", None))
                group = {
                    "key": group_key,
                    "title": item.TITLE,
                    "year": item.YEAR,
                    "type_key": mtype,
                    "identity_id": getattr(item, "IDENTITY_ID", None),
                    "anchor_provider": anchor_provider,
                    "anchor_external_id": anchor_external,
                    "metadata_ref": (
                        f"{anchor_provider}:{anchor_external}" if anchor_provider and anchor_external else ""
                    ),
                    "provider": anchor_provider,
                    "content_profile": getattr(item, "CONTENT_PROFILE", None) or "default",
                    "image": poster_url,
                    "type": media_type,
                    "media_type_name": resolved_type.display_name,
                    "media_kind": resolved_type.kind.value,
                    "vote": self._resolve_vote(item, rating_cache),
                    "tmdbid": item.TMDBID,
                    "backdrop": backdrop_url,
                    "poster": poster_url,
                    "overview": item.OVERVIEW,
                    "fav": fav,
                    "rssid": rssid,
                    "facets": {
                        "sites": set(),
                        "promos": {},
                        "release_groups": set(),
                        "resolutions": set(),
                        "videos": set(),
                        "seasons": {},
                        "episodes": {},
                    },
                    "torrents": [],
                }
                groups[group_key] = group

            group["torrents"].append(torrent)
            facets = group["facets"]
            if item.SITE:
                facets["sites"].add(str(item.SITE))
            facets["promos"][promo["value"]] = promo["name"]
            if video_encode:
                facets["videos"].add(video_encode)
            if respix:
                facets["resolutions"].add(respix)
            facets["release_groups"].add(releasegroup)
            if season_no is not None:
                facets["seasons"][season_no] = season_label(season_no)
            if ep_start is not None:
                stop = ep_end if ep_end is not None and ep_end >= ep_start else ep_start
                for episode in range(ep_start, stop + 1):
                    facets["episodes"][episode] = episode_label(episode)

        for group in groups.values():
            counts = year_counts.get(str(group["key"]))
            if counts and str(group["key"]).startswith("anchor:"):
                valid_years = [(year, count) for year, count in counts.items() if re.fullmatch(r"\d{4}", year)]
                if valid_years:
                    group["year"] = max(valid_years, key=lambda entry: entry[1])[0]
            group["torrents"].sort(key=self._torrent_sort)
            facets = group.pop("facets")
            group["facets"] = {
                "sites": sorted(facets["sites"]),
                "promos": [{"value": value, "name": name} for value, name in sorted(facets["promos"].items())],
                "release_groups": sorted(
                    facets["release_groups"], key=lambda value: (value == _UNKNOWN_RELEASE, value)
                ),
                "resolutions": sorted(facets["resolutions"], key=self._resolution_weight, reverse=True),
                "videos": sorted(facets["videos"]),
                "seasons": [{"number": number, "label": label} for number, label in sorted(facets["seasons"].items())],
                "episodes": [
                    {"number": number, "label": label} for number, label in sorted(facets["episodes"].items())
                ],
            }
        return MediaSearchResultDTO(total=total, items=list(groups.values()))

    @staticmethod
    def _season_episode_numbers(item, parsed_mtype: ProviderMediaType) -> tuple[int | None, int | None, int | None]:
        season_no = getattr(item, "SEASON_NUMBER", None)
        ep_start = getattr(item, "EPISODE_NUMBER", None)
        ep_end = getattr(item, "EPISODE_END", None)
        if parsed_mtype == ProviderMediaType.MOVIE:
            return None, None, None
        if season_no is None:
            season_no = season_number(getattr(item, "SEASON", None))
        if season_no is None or ep_start is None:
            parsed = parse_season_episode(
                getattr(item, "ES_STRING", None) or getattr(item, "SEASON_EPISODE", None) or ""
            )
            if season_no is None:
                season_no = parsed[0]
            if ep_start is None:
                ep_start, ep_end = parsed[1], parsed[2]
        if season_no is None:
            season_no = season_number(getattr(item, "ES_STRING", None))
        return (
            int(season_no) if season_no is not None else None,
            int(ep_start) if ep_start is not None else None,
            int(ep_end) if ep_end is not None else int(ep_start) if ep_start is not None else None,
        )

    @staticmethod
    def _torrent_sort(torrent: dict) -> tuple:
        return (
            -(torrent.get("season_number") or 0),
            0 if torrent.get("episode_number") is None else 1,
            -(torrent.get("episode_number") or 0),
            -(torrent.get("seeders") or 0),
        )

    @staticmethod
    def _proxy_url(value: object) -> str:
        if not value:
            return ""
        try:
            return ImageProxy.get_proxy_image_url(str(value), use_proxy=True)
        except Exception as exc:  # noqa: BLE001 - 图片代理失败不影响结果
            log.debug(f"[Search]图片代理失败: {exc}")
            return str(value)

    @staticmethod
    def _parse_res_type(res_type_str):
        """解析资源类型"""
        if res_type_str:
            try:
                res_mix = JsonUtils.loads(res_type_str)
            except Exception:
                return "", "", "", ""
            return (
                res_mix.get("restype") or "",
                res_mix.get("respix") or "",
                res_mix.get("reseffect") or "",
                res_mix.get("video_encode") or "",
            )
        return "", "", "", ""

    @staticmethod
    def _resolution_weight(res: str) -> int:
        """分辨率排序权重：高清在前"""
        r = (res or "").lower()
        if "8k" in r or "4320" in r:
            return 5
        if "4k" in r or "2160" in r:
            return 4
        if "1080" in r:
            return 3
        if "720" in r:
            return 2
        return 1 if r else 0
