"""Subscribe matcher — 判断种子是否命中用户订阅清单."""

import re
from typing import Any

import log
from app.db.repositories.config_repo_adapter import FilterGroupRepositoryAdapter, FilterRuleRepositoryAdapter
from app.domain.media_ref import normalize_identity_key
from app.domain.media_types import ProviderMediaType
from app.indexer.core.filter_engine import IndexerFilterEngine
from app.sites.site_cache import SiteCache
from app.sites.siteconf import SiteConf
from app.utils import StringUtils


class SubscribeMatcher:
    """订阅匹配器.

    匹配流程：
    1. 根据媒体类型（电影/电视剧）选择对应的订阅清单
    2. 优先按规范 identity_id 匹配，旧 tmdbid / 锚点仅作兼容回退
    3. 匹配成功后应用过滤规则（质量/分辨率/制作组/包含排除等）
    """

    def __init__(self, site_conf: SiteConf | None = None, filter_engine=None, site_cache: SiteCache | None = None):
        self._filter = filter_engine or IndexerFilterEngine()
        self._site_cache = site_cache
        self._site_conf = site_conf or SiteConf(site_engine=None)

    @staticmethod
    def _subscription_identity_id(rss_info: dict[str, Any]) -> str:
        identity_id = str(rss_info.get("identity_id") or "").strip()
        if identity_id:
            return identity_id
        metadata_ref = str(rss_info.get("metadata_ref") or "").strip()
        if metadata_ref.startswith("id:"):
            return metadata_ref[3:].strip()
        return ""

    @staticmethod
    def _media_identity_id(media_info: Any) -> str:
        identity_id = str(getattr(media_info, "identity_id", "") or "").strip()
        if identity_id and identity_id != "preview" and not identity_id.startswith("local:"):
            return identity_id
        metadata_ref = str(getattr(media_info, "metadata_ref", "") or "").strip()
        if metadata_ref.startswith("id:"):
            return metadata_ref[3:].strip()
        return ""

    @staticmethod
    def _split_subscription_names(rss_info: dict[str, Any]) -> list[str]:
        raw_values: list[Any] = [rss_info.get("name"), rss_info.get("series_title"), rss_info.get("keyword")]
        aliases = rss_info.get("aliases")
        if isinstance(aliases, str):
            raw_values.append(aliases)
        elif isinstance(aliases, (list, tuple, set)):
            raw_values.extend(aliases)
        names: list[str] = []
        for raw in raw_values:
            text = str(raw or "").strip()
            if not text:
                continue
            names.append(text)
            names.extend(part.strip() for part in re.split(r"[/|,，、;；]+", text) if part.strip())
        return names

    @staticmethod
    def _media_names(media_info: Any) -> list[str]:
        values = [
            getattr(media_info, "title", ""),
            getattr(media_info, "original_title", ""),
            getattr(media_info, "cn_name", ""),
            getattr(media_info, "en_name", ""),
            getattr(media_info, "rev_string", ""),
            getattr(media_info, "org_string", ""),
        ]
        aliases = getattr(media_info, "aliases", [])
        if isinstance(aliases, str):
            values.append(aliases)
        elif isinstance(aliases, (list, tuple, set)):
            values.extend(aliases)
        return [str(value).strip() for value in values if str(value or "").strip()]

    @staticmethod
    def _normalize_name(value: Any) -> str:
        return StringUtils.handler_special_chars(str(value or "")).upper().strip()

    @staticmethod
    def _year_number(value: Any) -> int | None:
        text = str(value or "").strip()
        return int(text[:4]) if len(text) >= 4 and text[:4].isdigit() else None

    @classmethod
    def _match_source_aliases(cls, media_info: Any, rss_info: dict[str, Any]) -> bool:
        """按订阅自身 provider 的标题/别名匹配，不要求跨来源关联."""
        if getattr(media_info, "type", None) == ProviderMediaType.MOVIE:
            sub_year = cls._year_number(rss_info.get("year"))
            media_year = cls._year_number(getattr(media_info, "year", ""))
            if sub_year and media_year and abs(sub_year - media_year) > 1:
                return False
        sub_names = {cls._normalize_name(name) for name in cls._split_subscription_names(rss_info)}
        media_names = {cls._normalize_name(name) for name in cls._media_names(media_info)}
        sub_names.discard("")
        media_names.discard("")
        for sub_name in sub_names:
            if len(sub_name) < 2:
                continue
            for media_name in media_names:
                if sub_name == media_name:
                    return True
                if len(sub_name) >= 4 and len(media_name) >= 4 and (sub_name in media_name or media_name in sub_name):
                    return True
        return False

    @staticmethod
    def _provider_groups(refs: set[str]) -> dict[str, set[str]]:
        groups: dict[str, set[str]] = {}
        for ref in refs:
            text = str(ref or "").strip()
            if not text or text.startswith("id:") or ":" not in text:
                continue
            provider, external = text.split(":", 1)
            provider = provider.strip().lower()
            external = external.strip()
            if provider and external:
                groups.setdefault(provider, set()).add(external)
        return groups

    @classmethod
    def _has_provider_conflict(cls, target_refs: set[str], media_refs: set[str]) -> bool:
        target_groups = cls._provider_groups(target_refs)
        media_groups = cls._provider_groups(media_refs)
        for provider in target_groups.keys() & media_groups.keys():
            if target_groups[provider].isdisjoint(media_groups[provider]):
                return True
        return False

    @staticmethod
    def _rss_legacy_refs(rss_info: dict[str, Any]) -> set[str]:
        refs: set[str] = set()
        metadata_ref = str(rss_info.get("metadata_ref") or "").strip()
        if metadata_ref and not metadata_ref.startswith("id:"):
            refs.add(normalize_identity_key(metadata_ref))
        provider = str(rss_info.get("anchor_provider") or "").strip()
        external = str(rss_info.get("anchor_external_id") or "").strip()
        if provider and external:
            refs.add(normalize_identity_key(f"{provider}:{external}"))
        tmdbid = str(rss_info.get("tmdbid") or "").strip()
        if tmdbid.isdigit() and int(tmdbid) > 0:
            refs.add(f"tmdb:{tmdbid}")
        refs.discard("")
        return refs

    @staticmethod
    def _media_legacy_refs(media_info: Any) -> set[str]:
        refs: set[str] = set()
        metadata_ref = str(getattr(media_info, "metadata_ref", "") or "").strip()
        if metadata_ref and not metadata_ref.startswith("id:"):
            refs.add(normalize_identity_key(metadata_ref))
        provider = str(getattr(media_info, "anchor_provider", "") or "").strip()
        external = str(getattr(media_info, "anchor_external_id", "") or "").strip()
        if provider and external:
            refs.add(normalize_identity_key(f"{provider}:{external}"))
        for attr_name, provider_key in (("tmdb_id", "tmdb"), ("douban_id", "douban"), ("bangumi_id", "bangumi")):
            value = str(getattr(media_info, attr_name, "") or "").strip()
            if value.isdigit() and int(value) > 0:
                refs.add(f"{provider_key}:{value}")
        refs.discard("")
        return refs

    def _match_identity(self, media_info, rss_info) -> bool:
        """规范身份优先；跨来源用订阅自身标题/别名匹配，同来源冲突严格拒绝."""
        subscription_identity_id = self._subscription_identity_id(rss_info)
        media_identity_id = self._media_identity_id(media_info)
        target_refs = self._rss_legacy_refs(rss_info)
        media_refs = self._media_legacy_refs(media_info)

        if subscription_identity_id and media_identity_id:
            if subscription_identity_id == media_identity_id:
                return True
            target_groups = self._provider_groups(target_refs)
            media_groups = self._provider_groups(media_refs)
            if (target_refs & media_refs) or self._has_provider_conflict(target_refs, media_refs):
                log.debug(
                    f"[SubscribeMatcher]{rss_info.get('name')} 规范身份与引用冲突: "
                    f"{subscription_identity_id} != {media_identity_id}"
                )
                return False
            if not target_groups or not media_groups:
                log.debug(
                    f"[SubscribeMatcher]{rss_info.get('name')} 规范身份不同且缺少跨源引用依据: "
                    f"{subscription_identity_id} != {media_identity_id}"
                )
                return False
            matched = self._match_source_aliases(media_info, rss_info)
            if matched:
                log.debug(
                    f"[SubscribeMatcher]{rss_info.get('name')} 跨源标题匹配: "
                    f"{subscription_identity_id} != {media_identity_id}"
                )
            return matched

        if target_refs and media_refs:
            if target_refs & media_refs:
                return True
            if self._has_provider_conflict(target_refs, media_refs):
                log.debug(
                    f"[SubscribeMatcher]{rss_info.get('name')} 同源兼容身份不匹配: "
                    f"{sorted(media_refs)} ∩ {sorted(target_refs)} = ∅"
                )
                return False

        if self._match_source_aliases(media_info, rss_info):
            log.debug(f"[SubscribeMatcher]{rss_info.get('name')} 按订阅元数据别名匹配")
            return True

        # 识别层没有产出任何身份时，才允许按标题回退。
        name = str(rss_info.get("name") or "")
        if not subscription_identity_id and not media_identity_id and name and self._fuzzy_name_match(name, media_info):
            log.debug(f"[SubscribeMatcher]{name} 无统一身份，按标题回退匹配")
            return True
        return False

    @staticmethod
    def _filter_signature(rss_info: dict) -> tuple:
        """订阅过滤要求签名：用于判断兄弟订阅是否可被同一共享下载满足"""
        return (
            rss_info.get("filter_restype") or "",
            rss_info.get("filter_pix") or "",
            rss_info.get("filter_team") or "",
            str(rss_info.get("filter_rule") or ""),
            rss_info.get("filter_include") or "",
            rss_info.get("filter_exclude") or "",
            str(rss_info.get("filter_free") or ""),
        )

    @staticmethod
    def _fuzzy_name_match(name, media_info) -> bool:
        """规范化子串匹配：防正则注入、大小写/标点鲁棒（替代裸 re.search）"""
        if not name:
            return True
        parts = [
            str(getattr(media_info, "rev_string", "") or ""),
            str(getattr(media_info, "title", "") or ""),
            str(getattr(media_info, "year", "") or ""),
        ]
        for attr in ("cn_name", "en_name", "original_title"):
            value = getattr(media_info, attr, "")
            if isinstance(value, str) and value:
                parts.append(value)
        aliases = getattr(media_info, "aliases", [])
        if isinstance(aliases, list):
            parts.extend(str(item) for item in aliases if item)
        search_title = " ".join(parts)
        n = StringUtils.handler_special_chars(name).upper().strip()
        t = StringUtils.handler_special_chars(search_title).upper().strip()
        return bool(n) and n in t

    def match(
        self,
        media_info,
        rss_movies,
        rss_tvs,
        site_id,
        site_filter_rule,
        site_cookie,
        site_parse,
        site_ua,
        site_headers,
        site_proxy,
        site_api_key=None,
        site_bearer_token=None,
    ):
        """判断种子是否命中订阅.

        :param media_info: 已识别的种子媒体信息
        :param rss_movies: 电影订阅清单 {rid: info}
        :param rss_tvs: 电视剧订阅清单 {rid: info}
        :return: (match_flag, match_msg_list, match_rss_info)
        """
        match_flag = False
        match_msg = []
        match_rss_info = {}
        upload_volume_factor = None
        download_volume_factor = None
        hit_and_run = False

        # ---------- 收集全部命中订阅（多用户同媒体 fan-out 记账用） ----------
        candidates: list[dict] = []
        if media_info.type == ProviderMediaType.MOVIE and rss_movies:
            for _rid, rss_info in rss_movies.items():
                rss_sites = rss_info.get("rss_sites")
                if rss_sites and media_info.site not in rss_sites:
                    continue

                name = rss_info.get("name")
                year = rss_info.get("year")
                tmdbid = rss_info.get("tmdbid")
                fuzzy_match = rss_info.get("fuzzy_match")

                if not fuzzy_match:
                    if (
                        rss_info.get("identity_id")
                        or rss_info.get("metadata_ref")
                        or rss_info.get("anchor_provider")
                        or rss_info.get("aliases")
                        or (tmdbid and not str(tmdbid).startswith("DB:"))
                    ):
                        if not self._match_identity(media_info, rss_info):
                            continue
                    else:
                        if year and str(media_info.year) not in [str(year), str(int(year) + 1), str(int(year) - 1)]:
                            continue
                        if name != media_info.title:
                            continue
                else:
                    if year and str(year) != str(media_info.year):
                        continue
                    if not (
                        self._fuzzy_name_match(name, media_info) or self._match_source_aliases(media_info, rss_info)
                    ):
                        continue

                candidates.append(rss_info)

        elif media_info.type != ProviderMediaType.MOVIE and rss_tvs:
            for _rid, rss_info in rss_tvs.items():
                rss_sites = rss_info.get("rss_sites")
                if rss_sites and media_info.site not in rss_sites:
                    continue

                name = rss_info.get("name")
                year = rss_info.get("year")
                season = rss_info.get("season")
                tmdbid = rss_info.get("tmdbid")
                fuzzy_match = rss_info.get("fuzzy_match")

                if not fuzzy_match:
                    if (
                        rss_info.get("identity_id")
                        or rss_info.get("metadata_ref")
                        or rss_info.get("anchor_provider")
                        or rss_info.get("aliases")
                        or (tmdbid and not str(tmdbid).startswith("DB:"))
                    ):
                        if not self._match_identity(media_info, rss_info):
                            continue
                    else:
                        if year and str(year) != str(media_info.year):
                            continue
                        if name != media_info.title:
                            continue
                    if season and season != media_info.get_season_string():
                        continue
                else:
                    if season and season != "S00" and season != media_info.get_season_string():
                        continue
                    if year and str(year) != str(media_info.year):
                        continue
                    if not (
                        self._fuzzy_name_match(name, media_info) or self._match_source_aliases(media_info, rss_info)
                    ):
                        continue

                candidates.append(rss_info)

        # 取第一个候选作为主匹配（保持原行为），其余为兄弟订阅
        if candidates:
            match_flag = True
            match_rss_info = candidates[0]
            # 命中后以订阅所选来源的元数据为准，并兼容回填旧 ID 字段
            rss_info = match_rss_info
            subscription_identity_id = self._subscription_identity_id(rss_info)
            media_identity_id = self._media_identity_id(media_info)
            cross_source_match = (
                bool(subscription_identity_id and media_identity_id and subscription_identity_id != media_identity_id)
                or not media_identity_id
            )
            if cross_source_match:
                if rss_info.get("name"):
                    media_info.title = str(rss_info["name"])
                if rss_info.get("year"):
                    media_info.year = str(rss_info["year"])
                if rss_info.get("content_profile"):
                    media_info.content_profile = str(rss_info["content_profile"])
            source_provider = str(rss_info.get("anchor_provider") or "").strip().lower()
            source_external = str(rss_info.get("anchor_external_id") or "").strip()
            if not (source_provider and source_external):
                metadata_ref = str(rss_info.get("metadata_ref") or "").strip()
                if ":" in metadata_ref and not metadata_ref.startswith("id:"):
                    source_provider, source_external = metadata_ref.split(":", 1)
            if not source_provider and str(rss_info.get("tmdbid") or "").strip().isdigit():
                source_provider = "tmdb"
                source_external = str(rss_info["tmdbid"])
            if source_provider == "tmdb" and source_external.isdigit():
                media_info.tmdb_id = int(source_external)
            elif source_provider == "douban" and source_external.isdigit():
                media_info.douban_id = int(source_external)
            if media_info.type != ProviderMediaType.MOVIE:
                sub_type = ProviderMediaType.from_value(rss_info.get("type") or "")
                # 订阅声明动漫时以动漫为准；已识别为动漫不因订阅属于电视剧表而降级
                if sub_type != ProviderMediaType.UNKNOWN and not (
                    media_info.type == ProviderMediaType.ANIME and sub_type == ProviderMediaType.SERIES
                ):
                    media_info.type = sub_type
                if rss_info.get("year") and not media_info.year:
                    media_info.year = rss_info["year"]
            # 兄弟订阅 id 挂到主匹配上，供下载完成后联动记账。
            # 仅联动过滤要求一致（质量/规则签名相同）且未开洗版的兄弟订阅，
            # 避免高要求用户（如要 4K）被低清共享副本错误满足。
            primary_sig = self._filter_signature(match_rss_info)
            primary_refs = self._rss_legacy_refs(match_rss_info)

            def _can_share_download(candidate: dict) -> bool:
                candidate_identity = self._subscription_identity_id(candidate)
                if subscription_identity_id and candidate_identity:
                    return candidate_identity == subscription_identity_id
                candidate_refs = self._rss_legacy_refs(candidate)
                if primary_refs or candidate_refs:
                    return bool(primary_refs & candidate_refs)
                return not (subscription_identity_id or candidate_identity)

            sibling_ids = [
                c.get("id")
                for c in candidates[1:]
                if c.get("id")
                and not c.get("over_edition")
                and self._filter_signature(c) == primary_sig
                and _can_share_download(c)
            ]
            if sibling_ids:
                match_rss_info = dict(match_rss_info)
                match_rss_info["sibling_rssids"] = sibling_ids

        # ---------- 匹配成功，应用过滤规则 ----------
        if not match_flag:
            match_msg.append(
                f"{media_info.org_string} 识别为 {media_info.get_title_string()} "
                f"{media_info.get_season_episode_string()} 不在订阅范围"
            )
            return False, match_msg, match_rss_info

        # 站点 Free 检测
        if site_parse and self._site_cache:
            if self._site_cache.check_ratelimit(site_id):
                match_msg.append("触发站点流控")
                return False, match_msg, match_rss_info

            try:
                torrent_attr = self._site_conf.check_torrent_attr(
                    torrent_url=media_info.page_url,
                    cookie=site_cookie,
                    api_key=site_api_key,
                    bearer_token=site_bearer_token,
                    ua=site_ua,
                    headers=site_headers,
                    proxy=site_proxy,
                )
            except Exception as err:
                log.error(f"[SubscribeMatcher] 解析站点属性失败: {err!s}")
                match_msg.append(f"站点属性解析失败: {err!s}")
                return False, match_msg, match_rss_info
            if torrent_attr.get("2xfree"):
                download_volume_factor = 0.0
                upload_volume_factor = 2.0
            elif torrent_attr.get("free"):
                download_volume_factor = 0.0
                upload_volume_factor = 1.0
            else:
                upload_volume_factor = 1.0
                download_volume_factor = 1.0
            if torrent_attr.get("hr"):
                hit_and_run = True
            media_info.set_torrent_info(
                upload_volume_factor=upload_volume_factor,
                download_volume_factor=download_volume_factor,
                hit_and_run=hit_and_run,
            )

        # 过滤规则
        filter_rule = match_rss_info.get("filter_rule") or site_filter_rule
        filter_dict = {
            "restype": match_rss_info.get("filter_restype"),
            "pix": match_rss_info.get("filter_pix"),
            "team": match_rss_info.get("filter_team"),
            "rule": filter_rule,
            "include": match_rss_info.get("filter_include"),
            "exclude": match_rss_info.get("filter_exclude"),
            "free": match_rss_info.get("filter_free"),
        }

        group_repo = FilterGroupRepositoryAdapter()
        rule_repo = FilterRuleRepositoryAdapter()

        # 基础条件过滤
        match_filter_flag, res_order, match_filter_msg = self._filter.check_torrent_filter(
            meta_info=media_info,
            filter_args=filter_dict,
            uploadvolumefactor=upload_volume_factor,
            downloadvolumefactor=download_volume_factor,
        )

        if match_filter_flag and filter_rule:
            # 站点规则过滤
            group = group_repo.get_by_id(int(filter_rule)) if str(filter_rule).isdigit() else None
            if group:
                rulegroup_info = group.to_dict()
                entities = rule_repo.get_by_group(group.id)
                filters_list = []
                for e in entities:
                    include_str = e.include or ""
                    exclude_str = e.exclude or ""
                    filters_list.append(
                        {
                            "include": [x.strip() for x in include_str.split(",") if x.strip()]
                            if include_str
                            else None,
                            "exclude": [x.strip() for x in exclude_str.split(",") if x.strip()]
                            if exclude_str
                            else None,
                            "size": None,
                            "free": e.note,
                            "pri": e.priority,
                        }
                    )
                match_filter_flag, res_order, rule_name = self._filter.check_rules(
                    media_info, rulegroup_info, filters_list
                )
                if not match_filter_flag:
                    match_filter_msg = f"{media_info.org_string} 不符合过滤规则 {rule_name} 要求"

        if not match_filter_flag:
            match_msg.append(match_filter_msg)
            return False, match_msg, match_rss_info

        match_msg.append(
            f"{media_info.org_string} 识别为 {media_info.get_title_string()} "
            f"{media_info.get_season_episode_string()} 匹配订阅成功"
        )
        match_msg.append(f"种子描述：{media_info.subtitle}")
        match_rss_info.update(
            {
                "res_order": res_order,
                "filter_rule": filter_rule,
                "upload_volume_factor": upload_volume_factor,
                "download_volume_factor": download_volume_factor,
            }
        )

        return True, match_msg, match_rss_info
