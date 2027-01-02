"""
结果过滤器

提供搜索结果的两阶段过滤：
1. local_filter：基于 meta_info 的本地轻量级过滤（无 TMDB 依赖）
2. match_filter：基于 TMDB 识别结果的匹配过滤

不依赖服务层，规则数据通过仓库层直接查询。
"""

import difflib
import re
import time

import log
from app.core.settings import settings
from app.db.repositories.config_repo_adapter import FilterGroupRepositoryAdapter, FilterRuleRepositoryAdapter
from app.domain.enums import ProgressKey
from app.domain.media_types import CORE_CONTENT_PROFILES, ProviderMediaType
from app.domain.parsed_torrent import ParsedTorrent
from app.indexer.core.batch_identifier import BatchIdentifier
from app.indexer.core.filter_engine import IndexerFilterEngine
from app.indexer.core.miss_collector import get_miss_collector
from app.indexer.core.models import FilterStats, SearchCandidate
from app.infrastructure.cache_system import get_cache_manager
from app.infrastructure.progress import ProgressTracker, ScopedProgressTracker
from app.media.identity.matcher import get_target_matcher
from app.media.identity.models import EDITION_MARKERS as _EDITION_MARKERS
from app.media.models import MediaInfo
from app.media.parser._metainfo import meta_info
from app.utils import StringUtils
from app.utils.chinese_utils import to_simplified

# 字幕/配音标签前缀（如 "中字攻壳机动队"），会污染名称比较需剥除
_CN_TAG_PREFIX_RE = re.compile(r"^(?:官方中字|中文字幕|中文字|中字|国配|粤配|日配|简中|繁中|简繁|繁简)")

# 命中置信度低于该值告警（canary：与 IdentityResolver._LOW_CONFIDENCE_WARN 一致）
_LOW_CONFIDENCE_WARN = 0.65

_MANGA_RESOURCE_HINTS = (
    "单行本",
    "單行本",
    "manga",
    "comic",
)

_VIDEO_RESOURCE_HINTS = (
    "1080p",
    "2160p",
    "720p",
    "480p",
    "web-dl",
    "webdl",
    "webrip",
    "bluray",
    "blu-ray",
    "bdrip",
    "h.264",
    "h264",
    "x264",
    "h.265",
    "h265",
    "x265",
    "hevc",
    "av1",
    "mkv",
    "mp4",
    "10bit",
)

_AUDIO_RESOURCE_HINTS = (
    "有声读物",
    "有声书",
    "广播剧",
    ".m4b",
    ".mp3",
    ".flac",
    ".ape",
)


def _is_audio_resource(name: str, labels: object, description: object) -> bool:
    """识别音频/有声书资源，避免电影搜索把演播音频当成视频资源。"""
    text = f"{name or ''} {labels or ''} {description or ''}".lower()
    if any(hint in text for hint in _AUDIO_RESOURCE_HINTS):
        return True
    return "演播" in text and ("aac" in text or "m4b" in text)


def _is_manga_resource(name: str, labels: object, description: object) -> bool:
    """识别漫画/汉化资源；视频资源误匹配漫画会污染搜索结果。"""
    text = f"{name or ''} {labels or ''} {description or ''}".lower()
    if any(hint in text for hint in _MANGA_RESOURCE_HINTS):
        return True
    # “汉化组”也可能发布视频字幕；有明确视频规格时不能按漫画过滤。
    if ("汉化组" in text or "漢化組" in text) and not any(hint in text for hint in _VIDEO_RESOURCE_HINTS):
        return True
    return ("vol." in text or "vol " in text) and ("chap." in text or "chapter" in text)


def _strip_cn_tag_prefix(name: str) -> str:
    """剥除中文名前的字幕/配音标签，剥空时返回原名"""
    stripped = _CN_TAG_PREFIX_RE.sub("", name).strip()
    return stripped or name


class ResultFilter:
    """
    结果过滤器

    内部通过 IndexerFilterEngine 进行纯逻辑计算，
    规则数据通过 FilterGroupRepositoryAdapter / FilterRuleRepositoryAdapter 从仓库层获取。
    """

    def __init__(
        self,
        media,
        indexer_filter_engine: IndexerFilterEngine | None = None,
        filter_group_repo: FilterGroupRepositoryAdapter | None = None,
        filter_rule_repo: FilterRuleRepositoryAdapter | None = None,
    ):
        self._engine = indexer_filter_engine or IndexerFilterEngine()
        self._media = media
        self._group_repo = filter_group_repo or FilterGroupRepositoryAdapter()
        self._rule_repo = filter_rule_repo or FilterRuleRepositoryAdapter()
        self._rule_cache = {}
        # 规则缓存时间戳/TTL：兜底应对“绕过应用直接改库”的场景，避免必须重启才能生效
        self._rule_cache_ts = 0.0
        try:
            self._rule_cache_ttl = float((settings.get("filter") or {}).get("rule_cache_ttl", 30) or 0)
        except TypeError, ValueError:
            self._rule_cache_ttl = 30.0

    def clear_cache(self):
        """清空规则缓存（规则/分组变更后由 FilterService 通知调用）。"""
        self._rule_cache.clear()
        self._rule_cache_ts = 0.0

    def _get_rules(self, rulegroup_id=None):
        """
        从仓库层获取规则组和规则列表，带本地缓存

        :return: (rulegroup_info: dict, filters: list)
        """
        cache_key = rulegroup_id if rulegroup_id is not None else "__default__"
        cache_fresh = self._rule_cache_ttl <= 0 or (time.monotonic() - self._rule_cache_ts) < self._rule_cache_ttl
        if cache_key in self._rule_cache and cache_fresh:
            return self._rule_cache[cache_key]

        if rulegroup_id:
            group = self._group_repo.get_by_id(int(rulegroup_id))
        else:
            groups = self._group_repo.get_all()
            group = None
            for g in groups:
                if g.default:
                    group = g
                    break

        if not group:
            rulegroup_info = {"name": "未配置"}
            filters = []
        else:
            rulegroup_info = group.to_dict()
            entities = self._rule_repo.get_by_group(group.id)
            filters = []
            for e in entities:
                include_str = e.include or ""
                exclude_str = e.exclude or ""
                filters.append(
                    {
                        "include": [x.strip() for x in include_str.splitlines() if x.strip()] if include_str else None,
                        "exclude": [x.strip() for x in exclude_str.splitlines() if x.strip()] if exclude_str else None,
                        "size": None,
                        "free": e.note,
                        "pri": e.priority,
                    }
                )

        self._rule_cache[cache_key] = (rulegroup_info, filters)
        self._rule_cache_ts = time.monotonic()
        log.info(
            f"[ResultFilter]加载规则组: {rulegroup_info.get('name')} "
            f"(ID={rulegroup_info.get('id')}), 规则数: {len(filters)}"
        )
        return rulegroup_info, filters

    def _check_full_filter(self, meta_info, filter_args, uploadvolumefactor, downloadvolumefactor):
        """
        完整过滤：基础条件 + 规则

        :return: (是否通过, 优先级, 信息)
        """
        match_flag, res_order, match_msg = self._engine.check_torrent_filter(
            meta_info=meta_info,
            filter_args=filter_args,
            uploadvolumefactor=uploadvolumefactor,
            downloadvolumefactor=downloadvolumefactor,
        )
        if not match_flag:
            return match_flag, res_order, match_msg

        rulegroup_id = filter_args.get("rule")
        rulegroup_info, filters = self._get_rules(rulegroup_id)
        match_flag, res_order, rule_name = self._engine.check_rules(meta_info, rulegroup_info, filters)
        if not match_flag:
            msg = (
                f"{meta_info.org_string} 大小：{StringUtils.str_filesize(meta_info.size)} "
                f"促销：{meta_info.get_volume_factor_string()} "
                f"不符合过滤规则 {rule_name} 要求"
            )
            return match_flag, res_order, msg

        return True, res_order, ""

    @staticmethod
    def quick_name_match(meta_info, match_media):
        """
        快速名称匹配：不调用 TMDB，仅通过名称判断是否可能匹配
        """
        if not meta_info or not match_media:
            return False
        # 年份冲突拒绝：种子有年份且与订阅年份偏差超过1年 → 不匹配
        meta_year = str(meta_info.year or "").strip()
        match_year = str(match_media.year or "").strip()
        if (
            meta_year
            and match_year
            and meta_year.isdigit()
            and match_year.isdigit()
            and int(meta_year) > 0
            and int(match_year) > 0
        ):
            if abs(int(meta_year) - int(match_year)) > 1:
                return False

        # 类型冲突拒绝：电影 ≠ 剧集/动漫（互斥），动漫和剧集双向兼容
        _anime_tv = {ProviderMediaType.SERIES, ProviderMediaType.ANIME}
        _torrent_type = meta_info.type
        if not _torrent_type or _torrent_type == ProviderMediaType.SERIES:
            _source = str(meta_info.rev_string or meta_info.org_string or "")
            if re.search(r"(?i)\[movie[^\[\]]*\]", _source):
                _torrent_type = ProviderMediaType.MOVIE
        if (
            _torrent_type
            and _torrent_type != ProviderMediaType.UNKNOWN
            and match_media.type
            and match_media.type != ProviderMediaType.UNKNOWN
        ):
            if not ({_torrent_type, match_media.type} <= _anime_tv):
                if _torrent_type != match_media.type:
                    return False

        def _norm(name):
            if not name:
                return ""
            cleaned = _strip_cn_tag_prefix(
                StringUtils.handler_special_chars(str(name)).upper().strip()  # type: ignore[union-attr]
            )
            # 年份/季号由独立字段处理，不能把 2026、第二季、S02 当作标题的一部分
            cleaned = re.sub(r"第\s*[0-9一二三四五六七八九十]+\s*季", " ", cleaned)
            cleaned = re.sub(r"(?i)(?:[Ss]|Season\s*)\s*\d{1,2}\b", " ", cleaned)
            return re.sub(r"(?<!\d)(?:19|20)\d{2}(?!\d)", "", cleaned).strip()

        # 中文虚词归一化：去掉 "的"/"之"/"与"/"和" 等，解决 "黄泉使者" vs "黄泉的使者"
        def _cn_simplify(name):
            if not name:
                return ""
            if not any("\u4e00" <= c <= "\u9fff" for c in name):
                return name
            simplified = to_simplified(name)
            return re.sub(r"[\u7684\u4e4b\u4e0e\u548c\u4e4e\u4e4b]", "", simplified)

        def _has_cjk(s):
            return bool(re.search(r"[\u3000-\u9fff]", s))

        def _extract_conflicting_year(mi, expected_year):
            source = mi.org_string or mi.rev_string or ""
            found = re.findall(r"(?<!\d)(19\d{2}|20[0-4]\d)(?!\d)", str(source))
            for y in found:
                if y.isdigit() and expected_year.isdigit() and int(expected_year) > 0:
                    if abs(int(y) - int(expected_year)) > 1:
                        return y
            return None

        _EDITION_SET = _EDITION_MARKERS  # 局部引用，略快

        match_names = {
            _norm(match_media.title),
            _norm(match_media.cn_name),
            _norm(match_media.en_name),
            _norm(match_media.original_title),
        }
        # provider 别名（如猪猪的 "Lets Go"）也必须参与召回，不能只比 title/en_name。
        for alias in getattr(match_media, "aliases", None) or []:
            match_names.add(_norm(alias))
        match_names.discard("")
        match_names_non_cjk = [name for name in match_names if not _has_cjk(name)]
        meta_en_norm = _norm(getattr(meta_info, "en_name", None))

        meta_names = {
            _norm(meta_info.title),
            _norm(meta_info.cn_name),
            _norm(meta_info.en_name),
            _norm(getattr(meta_info, "description", "")),
        }
        meta_names.discard("")

        # 简介可能包含中文别名；标题为英文时，不能因标题语言不同直接拒绝。
        description_norm = _norm(getattr(meta_info, "description", ""))
        if description_norm:
            for match_name in match_names:
                if match_name and match_name in description_norm:
                    return True

        if not match_names or not meta_names:
            return False

        # 成人标题通常是“品牌 + 演员/日期/分辨率”，不能用整串比例做快速门禁
        if str(getattr(match_media, "content_profile", "") or "") not in ("", "default"):
            for mn in meta_names:
                for mmn in match_names:
                    if len(mmn) >= 3 and (mn.startswith(mmn) or mmn.startswith(mn)):
                        return True

        if meta_names & match_names:
            # 所有 meta 名都在 match 中才算可靠；否则另一半名包含区分信息
            if meta_names.issubset(match_names):
                return True
            # 去掉年份后存在完整长名相等，视为同一作品（如 Resident Evil 2026 vs Resident Evil）
            shared = meta_names & match_names
            if any(len(name) >= 6 for name in shared):
                return True
            # 有多个名称但未全部匹配 → 存在区分信息，不走快速匹配
            if len(meta_names) > 1:
                return False

        for mn in meta_names:
            if len(mn) < 3:
                continue
            for mmn in match_names:
                if len(mmn) < 3:
                    continue
                if mn == mmn:
                    return True
                # 子串匹配：两个方向用不同阈值
                # 订阅名 in 种子名（如 "GHOSTINTHESHELL" in "GHOSTINTHESHELLSAC2045S02"）→ 高阈值防误匹配
                # 种子名 in 订阅名 → 低阈值（订阅更具体）
                if _has_cjk(mn) and _has_cjk(mmn) and mmn.startswith(mn) and len(mn) >= 3:
                    # “凡人修仙传” vs “凡人修仙传：星海飞驰” 属于同一主系列。
                    return True
                if _has_cjk(mn) == _has_cjk(mmn):
                    if mmn in mn:
                        if len(mmn) / len(mn) >= 0.85:
                            # 非 CJK 精确匹配时，检查 CJK 名称是否含衍生词（特别篇/OVA 等）
                            if not _has_cjk(mn):
                                _mcn = _cn_simplify(meta_info.cn_name or meta_info.title or "")
                                _scn = _cn_simplify(match_media.cn_name or match_media.title or "")
                                if _mcn and _scn and _has_cjk(_mcn) and _has_cjk(_scn):
                                    if _scn in _mcn:
                                        _extra = _mcn[len(_scn) :].strip()
                                        if _extra and all("\u4e00" <= c <= "\u9fff" for c in _extra):
                                            if any(m in _extra for m in _EDITION_SET):
                                                continue
                            return True
                    elif mn in mmn:
                        if len(mn) / len(mmn) >= 0.6:
                            if not _has_cjk(mn) and meta_info.cn_name and re.search(r"[A-Za-z]", meta_info.cn_name):
                                continue
                            # 非 CJK 匹配时，检查 CJK 名称是否含衍生词（特别篇/OVA 等）
                            if not _has_cjk(mn):
                                _mcn = _cn_simplify(meta_info.cn_name or meta_info.title or "")
                                _scn = _cn_simplify(match_media.cn_name or match_media.title or "")
                                if _mcn and _scn and _has_cjk(_mcn) and _has_cjk(_scn):
                                    if _scn in _mcn:
                                        _extra = _mcn[len(_scn) :].strip()
                                        if _extra and all("\u4e00" <= c <= "\u9fff" for c in _extra):
                                            if any(m in _extra for m in _EDITION_SET):
                                                continue
                            return True
                # 中文虚词归一化后二次匹配（全中文后缀=元数据标签，宽松；含英文/数字=衍生，严格）
                mn_simp = _cn_simplify(mn)
                mmn_simp = _cn_simplify(mmn)
                if mn_simp and mmn_simp:
                    if mn_simp == mmn_simp:
                        return True
                    if _has_cjk(mn_simp) and _has_cjk(mmn_simp):
                        if mmn_simp in mn_simp:
                            extra = mn_simp.replace(mmn_simp, "", 1)
                            if extra and all("\u4e00" <= c <= "\u9fff" for c in extra):
                                threshold = 0.65 if any(m in extra for m in _EDITION_SET) else 0.4
                            else:
                                threshold = 0.85
                            if len(mmn_simp) / len(mn_simp) >= threshold:
                                if threshold < 0.5:
                                    _conflict = _extract_conflicting_year(meta_info, match_year)
                                    if _conflict:
                                        continue
                                    if meta_en_norm and match_names_non_cjk:
                                        _found = any(
                                            (meta_en_norm == _match_en or _match_en in meta_en_norm)
                                            and len(_match_en) / len(meta_en_norm) >= 0.7
                                            for _match_en in match_names_non_cjk
                                        )
                                        if not _found:
                                            continue
                                return True
                        if mn_simp in mmn_simp:
                            extra = mmn_simp.replace(mn_simp, "", 1)
                            if extra and all("\u4e00" <= c <= "\u9fff" for c in extra):
                                threshold = 0.65 if any(m in extra for m in _EDITION_SET) else 0.4
                            else:
                                threshold = 0.85
                            if len(mn_simp) / len(mmn_simp) >= threshold:
                                if threshold < 0.5:
                                    _conflict = _extract_conflicting_year(meta_info, match_year)
                                    if _conflict:
                                        continue
                                    if meta_en_norm and match_names_non_cjk:
                                        _found = any(
                                            (meta_en_norm == _match_en or _match_en in meta_en_norm)
                                            and len(_match_en) / len(meta_en_norm) >= 0.7
                                            for _match_en in match_names_non_cjk
                                        )
                                        if not _found:
                                            continue
                                return True
                    elif mmn_simp in mn_simp or mn_simp in mmn_simp:
                        if not _has_cjk(mn_simp) and meta_info.cn_name:
                            cn_norm = _norm(meta_info.cn_name)
                            _cn_match = False
                            for _mmn in match_names:
                                if _has_cjk(_mmn) and (cn_norm == _mmn or _mmn in cn_norm):
                                    if cn_norm == _mmn or len(_mmn) / len(cn_norm) >= 0.75:
                                        _cn_match = True
                                        break
                            if not _cn_match:
                                continue
                        shorter = min(len(mn_simp), len(mmn_simp))
                        longer = max(len(mn_simp), len(mmn_simp))
                        if shorter / longer >= 0.5:
                            return True
                # SequenceMatcher 兜底：CJK↔CJK 高阈值（防 "攻壳机动队2"→攻壳机动队），
                # 其他语言保持 0.86
                shorter_len = min(len(mn), len(mmn))
                longer_len = max(len(mn), len(mmn))
                if shorter_len / longer_len >= 0.75:
                    _both_cjk = _has_cjk(mn) and _has_cjk(mmn)
                    _seq_threshold = 0.92 if _both_cjk else 0.86
                    if difflib.SequenceMatcher(None, mn, mmn).ratio() >= _seq_threshold:
                        if _has_cjk(mn) == _has_cjk(mmn):
                            return True

        return False

    @staticmethod
    def _is_second_season_title(name: str) -> bool:
        """识别标题中的第二季标记；豆瓣单季条目常把“2”写在标题里而非 S02."""
        text = str(name or "")
        return bool(
            re.search(
                r"(?:第\s*[二2]\s*季|\bS02\b|\bSeason[ ._-]?2\b|\bPart[ ._-]?2\b|\bII\b|"
                r"[\u4e00-\u9fffA-Za-z][ ._-]2(?:[ ._-]|$))",
                text,
                re.IGNORECASE,
            )
        )

    @staticmethod
    def _title_specific_without_year(torrent_name: str, match_media) -> bool:
        """无年份时判断标题是否足够具体，避免只命中系列前缀.

        允许：Resident Evil The Umbrella Chronicles（同作品完整标题）
        拒绝：RESIDENT EVIL 2 -CODEX（只命中 Resident Evil，且多出续集数字）
        """
        text = re.sub(r"-[a-z0-9@._]+$", " ", str(torrent_name or ""), flags=re.IGNORECASE)
        compact = "".join(ch for ch in text.casefold() if ch.isalnum())
        tokens = re.findall(r"[a-z]+|\d+", text.casefold())
        tech_tokens = {
            "pc",
            "act",
            "repack",
            "proper",
            "internal",
            "complete",
            "multi",
            "dual",
            "web",
            "webdl",
            "webrip",
            "bluray",
            "blu",
            "ray",
            "remux",
            "hdrip",
            "dvdrip",
            "brrip",
            "bdrip",
            "hdtv",
            "uhd",
            "4k",
            "2160p",
            "1080p",
            "720p",
            "480p",
            "hdr",
            "hdr10",
            "dv",
            "dolby",
            "vision",
            "10bit",
            "8bit",
            "hevc",
            "avc",
            "h264",
            "h265",
            "x264",
            "x265",
            "av1",
            "ddp",
            "dd",
            "dts",
            "truehd",
            "atmos",
            "aac",
            "ac3",
            "flac",
            "lpcm",
            "audio",
            "audios",
            "sub",
            "subs",
            "chs",
            "cht",
            "gb",
            "big5",
            "itunes",
            "amzn",
            "nf",
            "dsnp",
            "hmax",
            "ma",
            "dl",
            "p",
            "i",
            "hdr10plus",
            "diy",
            "remastered",
            "uncut",
            "extended",
            "theatrical",
            "imax",
        }
        for attr in ("original_title", "en_name", "title", "cn_name"):
            candidate = str(getattr(match_media, attr, "") or "").strip()
            if not candidate:
                continue
            cand_compact = "".join(ch for ch in candidate.casefold() if ch.isalnum())
            if not cand_compact:
                continue
            if any("\u4e00" <= ch <= "\u9fff" for ch in candidate):
                if cand_compact in compact:
                    return True
                continue
            cand_tokens = re.findall(r"[a-z]+|\d+", candidate.casefold())
            if not cand_tokens:
                continue
            for index in range(len(tokens) - len(cand_tokens) + 1):
                if tokens[index : index + len(cand_tokens)] != cand_tokens:
                    continue
                rest = tokens[:index] + tokens[index + len(cand_tokens) :]
                if rest and rest[0].isdigit() and 1 <= int(rest[0]) <= 9:
                    continue
                # 多出来的英文词必须是技术/版本标记；Requiem、trilogy、collection 等
                # 说明是另一部作品或合集，不能因为共享系列名就匹配。
                unknown = [token for token in rest if token.isalpha() and token not in tech_tokens]
                if not unknown:
                    return True
        return False

    @staticmethod
    def _allow_without_year(cand, torrent_name: str, match_media) -> bool:
        """内容编号/身份已锚定（identity_anchored）时不再用无年份标题规则误杀."""
        if getattr(cand, "identity_anchored", False):
            return True
        return ResultFilter._title_specific_without_year(torrent_name, match_media)

    @staticmethod
    def _type_compatible(a, b):
        if a == b:
            return True
        return bool(
            a in (ProviderMediaType.SERIES, ProviderMediaType.ANIME)
            and b in (ProviderMediaType.SERIES, ProviderMediaType.ANIME)
        )

    def local_filter(self, result_array, filter_args, match_media=None, search_name=""):
        """
        第一阶段：本地轻量级过滤

        :param result_array: 原始结果列表，每个元素为 dict，需包含站点元信息字段
        :return: (candidates, direct_results, stats)
        """
        candidates = []
        direct_results = []
        stats = FilterStats()

        def _norm(name):
            if not name:
                return ""
            if isinstance(name, str):
                return StringUtils.handler_special_chars(name).upper().strip()  # type: ignore[union-attr]
            return ""

        for item in result_array:
            torrent_name = item.get("title")
            description = item.get("description")
            if torrent_name:
                torrent_name = re.sub(r"\|\d+(\|\d+)?$", "", torrent_name)
            if not torrent_name:
                stats.index_error += 1
                continue

            # 外部 HTTP/索引器 provider 在无元数据匹配的手动搜索中直出，
            # 避免成人番号等无法被本地解析器识别的标题被过滤掉。
            if item.get("_external_indexer") and not match_media:
                # 直出也要先解析标题，保留动漫/剧集的季集信息；
                # 只有完全无法解析时才退回 movie。
                mi = meta_info(title=torrent_name, subtitle=description, feedback_source="indexer_result_filter")
                if not mi.get_name():
                    mi = meta_info(
                        title=torrent_name,
                        subtitle=description,
                        mtype=ProviderMediaType.MOVIE,
                        feedback_source="indexer_result_filter",
                    )
                mi.set_torrent_info(
                    site=item.get("_indexer_name", ""),
                    site_order=item.get("_indexer_order", 0),
                    enclosure=item.get("enclosure") or "",
                    size=item.get("size"),
                    seeders=item.get("seeders"),
                    peers=item.get("peers"),
                    description=description,
                    page_url=item.get("page_url"),
                    upload_volume_factor=item.get("uploadvolumefactor") or 1.0,
                    download_volume_factor=item.get("downloadvolumefactor") or 1.0,
                )
                if mi not in direct_results:
                    stats.index_sucess += 1
                    direct_results.append(mi)
                continue

            enclosure = item.get("enclosure")
            size = item.get("size")
            seeders = item.get("seeders")
            peers = item.get("peers")
            page_url = item.get("page_url")
            uv = item.get("uploadvolumefactor")
            dv = item.get("downloadvolumefactor")
            uploadvolumefactor = round(float(uv), 1) if uv not in (None, "") else 1.0
            downloadvolumefactor = round(float(dv), 1) if dv not in (None, "") else 1.0
            imdbid = item.get("imdbid")
            labels = item.get("labels")
            indexer_name = item.get("_indexer_name", "")
            indexer_order = item.get("_indexer_order", 0)
            indexer_public = item.get("_indexer_public", False)
            # 公开站(BT站)无魔力/分享率系统，种子均为免费
            if indexer_public:
                downloadvolumefactor = 0.0

            if filter_args.get("seeders") and not indexer_public and str(seeders) == "0":
                log.info(f"[ResultFilter]{torrent_name} 做种数为0")
                stats.index_rule_fail += 1
                continue

            profile = str(filter_args.get("content_profile") or "").strip()
            # 解析缓存只能加速，不能决定正确性：每次从原始标题重新解析，避免旧缓存
            # 把 SFSub 这类标题解析成 type=unknown/episode=None 后污染整条管道。
            mtype = ProviderMediaType.MOVIE if profile and profile not in CORE_CONTENT_PROFILES else None
            mi = meta_info(
                title=torrent_name,
                subtitle=f"{labels} {description}",
                mtype=mtype,
                feedback_source="indexer_result_filter",
            )
            mi.parsed_seed = ParsedTorrent.from_media(mi)
            # quick_name_match 会用 description 里的中文别名做召回；必须在身份门禁前写入，
            # 否则英文标题的单集（如 Lets Go S01E24）会因缺少中文名被误拒绝。
            if description and not getattr(mi, "description", None):
                mi.description = description
            # 若标题未解析出中文名，尝试从 description 中提取与目标媒体匹配的中文短语
            if not mi.cn_name and description and match_media:
                desc = str(description)
                i = 0
                while i < len(desc):
                    while i < len(desc) and not ("\u4e00" <= desc[i] <= "\u9fff"):
                        i += 1
                    start = i
                    while i < len(desc) and "\u4e00" <= desc[i] <= "\u9fff":
                        i += 1
                    if i - start >= 2:
                        phrase: str = desc[start:i]
                        p_norm = str(StringUtils.handler_special_chars(phrase)).upper().strip()
                        m_norm = str(StringUtils.handler_special_chars(match_media.cn_name or "")).upper().strip()
                        t_norm = str(StringUtils.handler_special_chars(match_media.title or "")).upper().strip()
                        matched_cn = bool(m_norm and (p_norm == m_norm or p_norm in m_norm or m_norm in p_norm))
                        matched_title = bool(t_norm and (p_norm == t_norm or p_norm in t_norm or t_norm in p_norm))
                        if p_norm and (matched_cn or matched_title):
                            _, cleaned, _, _, _, _ = StringUtils.get_keyword_from_string(phrase)
                            # 剥除字幕/配音标签前缀（如 "中字攻壳机动队" → "攻壳机动队"）
                            mi.cn_name = _strip_cn_tag_prefix(cleaned or phrase)
                            log.info(f"[ResultFilter]{torrent_name} 从 description 提取中文名: {mi.cn_name}")
                            break
            # 非默认内容画像可能只有番号/内容 ID（没有中英文标题）；用搜索目标锚点做通用兜底，
            # 不在这层写死任何 provider 或内容类型。
            if not mi.get_name() and match_media:
                name_candidates = [
                    getattr(match_media, "title", None),
                    getattr(match_media, "cn_name", None),
                    getattr(match_media, "en_name", None),
                    getattr(match_media, "anchor_external_id", None),
                ]
                for candidate in name_candidates:
                    candidate_text = str(candidate or "").strip()
                    if len(_norm(candidate_text)) >= 3 and _norm(candidate_text) in _norm(torrent_name):
                        fallback_name = str(getattr(match_media, "title", None) or candidate_text)
                        if StringUtils.is_all_chinese(fallback_name):
                            mi.cn_name = fallback_name
                        else:
                            mi.en_name = fallback_name
                        mi.title = fallback_name
                        mi.org_string = torrent_name
                        break

            if not mi.get_name():
                log.info(
                    f"[ResultFilter]{torrent_name} 无法识别到名称 "
                    f"(cn={mi.cn_name!r}, en={mi.en_name!r}, "
                    f"org={getattr(mi, 'org_string', None)!r})"
                )
                stats.index_match_fail += 1
                continue

            mi.set_torrent_info(
                size=size,
                imdbid=imdbid,
                upload_volume_factor=uploadvolumefactor,
                download_volume_factor=downloadvolumefactor,
                labels=labels,
            )

            target_type = filter_args.get("type")
            target_type_value = target_type.value if hasattr(target_type, "value") else str(target_type or "")
            if target_type_value in {"movie", "tv", "anime"} and _is_audio_resource(torrent_name, labels, description):
                log.info(f"[ResultFilter]{torrent_name} 是音频/有声书资源，不匹配 {target_type_value}")
                stats.index_rule_fail += 1
                continue

            if target_type_value in {"movie", "tv", "anime"} and _is_manga_resource(torrent_name, labels, description):
                log.info(f"[ResultFilter]{torrent_name} 是漫画/汉化资源，不匹配 {target_type_value}")
                stats.index_rule_fail += 1
                continue

            if mi.type == ProviderMediaType.SERIES and filter_args.get("type") == ProviderMediaType.MOVIE:
                log.info(
                    f"[ResultFilter]{torrent_name} 是 {mi.type.value}，不匹配类型：{filter_args.get('type').value}"
                )
                stats.index_rule_fail += 1
                continue

            match_flag, res_order, match_msg = self._check_full_filter(
                meta_info=mi,
                filter_args=filter_args,
                uploadvolumefactor=uploadvolumefactor,
                downloadvolumefactor=downloadvolumefactor,
            )
            if not match_flag:
                log.info(f"[ResultFilter]{match_msg}")
                stats.index_rule_fail += 1
                continue

            if not match_media:
                # 无 TMDB 匹配时用 filter_args 年份 + search_name 做基础过滤
                filter_year = str(filter_args.get("year", "") or "").strip()
                if filter_year and mi.year:
                    mi_year = str(mi.year).strip()
                    if mi_year.isdigit() and filter_year.isdigit():
                        if abs(int(mi_year) - int(filter_year)) > 1:
                            log.info(
                                f"[ResultFilter]{torrent_name} 年份冲突 (种子={mi_year}, 搜索={filter_year})，跳过"
                            )
                            stats.index_match_fail += 1
                            continue
                # 先写入简介，quick_name_match 才能用中文别名匹配英文标题。
                if description and not getattr(mi, "description", None):
                    mi.description = description
                # search_name 伪匹配：种子名与搜索词差异大时跳过
                if search_name and mi.get_name() and match_media:
                    _sn_norm = _norm(search_name)
                    _mi_norm = _norm(mi.get_name())
                    if _sn_norm and _mi_norm and len(_sn_norm) >= 3 and len(_mi_norm) >= 3:
                        if _sn_norm not in _mi_norm and _mi_norm not in _sn_norm:
                            sn_ratio = difflib.SequenceMatcher(None, _sn_norm, _mi_norm).ratio()
                            if sn_ratio < 0.4:
                                log.info(
                                    f"[ResultFilter]{torrent_name} 名称不匹配搜索词"
                                    f" (种子={_mi_norm}, 搜索={_sn_norm}, ratio={sn_ratio:.2f})，跳过"
                                )
                                stats.index_match_fail += 1
                                continue
                if search_name and not mi.title:
                    mi.title = search_name
                if search_name and not mi.cn_name and StringUtils.is_all_chinese(search_name):
                    mi.cn_name = search_name
                media_info = mi
                media_info.set_torrent_info(
                    site=indexer_name,
                    site_order=indexer_order,
                    enclosure=enclosure,
                    res_order=res_order,
                    filter_rule=filter_args.get("rule"),
                    size=size,
                    seeders=seeders,
                    peers=peers,
                    description=description,
                    page_url=page_url,
                    upload_volume_factor=uploadvolumefactor,
                    download_volume_factor=downloadvolumefactor,
                )
                if media_info not in direct_results:
                    stats.index_sucess += 1
                    direct_results.append(media_info)
                else:
                    stats.index_rule_fail += 1
                continue

            if mi.imdb_id and match_media.imdb_id and str(mi.imdb_id) == str(match_media.imdb_id):
                log.debug(f"[ResultFilter]{torrent_name} IMDB匹配成功，跳过TMDB查询")
                candidates.append(
                    SearchCandidate(
                        item=item,
                        meta_info=mi,
                        res_order=res_order,
                        identity_anchored=True,
                        media_info=self._media.merge_media_info(mi, match_media),
                        indexer_name=indexer_name,
                        indexer_order=indexer_order,
                        indexer_public=indexer_public,
                    )
                )
                continue

            if not match_media:
                # 没有元数据身份时，手动关键词搜索不能再用名称门禁全部拒绝。
                candidates.append(
                    SearchCandidate(
                        item=item,
                        meta_info=mi,
                        res_order=res_order,
                        identity_anchored=True,
                        media_info=mi,
                        indexer_name=indexer_name,
                        indexer_order=indexer_order,
                        indexer_public=indexer_public,
                    )
                )
                continue

            qnm_result = self.quick_name_match(mi, match_media)
            anchor_provider = str(getattr(match_media, "anchor_provider", "") or "")
            raw_tmdb = str(getattr(match_media, "tmdb_id", "") or "")
            external_identity_anchor = bool(
                (anchor_provider and anchor_provider != "tmdb")
                or getattr(match_media, "douban_id", None)
                or (raw_tmdb and not raw_tmdb.isdigit())
            )
            log.info(
                f"[ResultFilter]{torrent_name} quick_name_match: {qnm_result}, "
                f"meta_name={mi.get_name()}, match_name={match_media.get_name()}"
            )
            if qnm_result:
                # ADR-014：qnm 降级为召回门；非 TMDB 锚点直接走本地匹配，不再调用 TMDB
                log.info(f"[ResultFilter]{torrent_name} 快速名称匹配，走身份层识别")
                candidates.append(
                    SearchCandidate(
                        item=item,
                        meta_info=mi,
                        res_order=res_order,
                        identity_anchored=external_identity_anchor,
                        media_info=mi,
                        indexer_name=indexer_name,
                        indexer_order=indexer_order,
                        indexer_public=indexer_public,
                    )
                )
                continue

            # cn_name 部分匹配但 en_name 别名不同 → 低置信候选
            _mi_names = set()
            for n in (mi.title, mi.cn_name, mi.en_name):
                if n and isinstance(n, str):
                    _mi_names.add(StringUtils.handler_special_chars(n).upper().strip())
            _mm_names = set()
            for n in (match_media.title, match_media.cn_name, match_media.en_name, match_media.original_title):  # type: ignore[union-attr]
                if n and isinstance(n, str):
                    _mm_names.add(StringUtils.handler_special_chars(n).upper().strip())
            _mi_names.discard("")
            _mm_names.discard("")
            if _mi_names & _mm_names:
                log.info(f"[ResultFilter]{torrent_name} 中文名匹配但英文名不同，低置信走本地匹配")
                candidates.append(
                    SearchCandidate(
                        item=item,
                        meta_info=mi,
                        res_order=res_order,
                        identity_anchored=external_identity_anchor,
                        media_info=mi,
                        indexer_name=indexer_name,
                        indexer_order=indexer_order,
                        indexer_public=indexer_public,
                    )
                )
                continue

            log.info(f"[ResultFilter]{torrent_name} 快速名称不匹配，跳过")
            get_miss_collector().record(indexer_name, torrent_name, "quick_name_miss")
            stats.index_match_fail += 1
            continue

        return candidates, direct_results, stats

    @staticmethod
    def _use_target_matcher() -> bool:
        """ADR-014 P3 灰度开关：TargetMatcher 统一判等"""
        return bool(settings.get("laboratory").get("target_matcher"))

    @staticmethod
    def _apply_parsed_season_episode(media_info: MediaInfo, parsed_info: MediaInfo) -> MediaInfo:
        """季集/资源标签是种子属性，身份缓存不能覆盖它们。"""
        if media_info.seeds_season is not None or media_info.seeds_episode is not None:
            # remap 已生效的季集优先；缺失字段仍从当前种子补。
            if media_info.begin_episode is None and parsed_info.begin_episode is not None:
                media_info.begin_episode = parsed_info.begin_episode
                media_info.end_episode = parsed_info.end_episode
            for field in (
                "resource_team",
                "resource_pix",
                "resource_type",
                "resource_effect",
                "video_encode",
                "audio_encode",
            ):
                if not getattr(media_info, field, None):
                    value = getattr(parsed_info, field, None)
                    if value:
                        setattr(media_info, field, value)
            media_info.parsed_seed = ParsedTorrent.from_media(media_info)
            return media_info
        for field in (
            "resource_team",
            "resource_pix",
            "resource_type",
            "resource_effect",
            "video_encode",
            "audio_encode",
        ):
            value = getattr(parsed_info, field, None)
            if value:
                setattr(media_info, field, value)
        if parsed_info.begin_episode is not None:
            media_info.begin_episode = parsed_info.begin_episode
            media_info.end_episode = parsed_info.end_episode
        if parsed_info.begin_season is not None:
            media_info.begin_season = parsed_info.begin_season
            media_info.end_season = parsed_info.end_season
        media_info.parsed_seed = ParsedTorrent.from_media(media_info)
        return media_info

    def match_filter(
        self,
        candidates,
        match_media,
        filter_args,
        progress: ProgressTracker | ScopedProgressTracker | None = None,
        progress_key=ProgressKey.Search,
    ):
        """
        第三阶段：TMDB 匹配及后续过滤

        :param progress: 进度追踪器，传入时按处理进度在 85~95 区间细分上报
        :return: (matched_results, stats)
        """
        ret_array = []
        stats = FilterStats()
        media_ident_cache = get_cache_manager().get_or_create("media_ident", "memory", maxsize=2000, ttl=3600)

        total = len(candidates)
        report_step = max(1, total // 10)
        for idx, cand in enumerate(candidates):
            if progress and idx and idx % report_step == 0:
                progress.update_max(
                    value=85 + int(idx / total * 10),
                    text=f"TMDB 匹配过滤 {idx}/{total} ...",
                    ptype=progress_key,
                )
            item = cand.item
            meta_info = cand.meta_info
            res_order = cand.res_order
            torrent_name = item.get("title")
            description = item.get("description")
            size = item.get("size")
            seeders = item.get("seeders")
            peers = item.get("peers")
            page_url = item.get("page_url")
            uv = item.get("uploadvolumefactor")
            dv = item.get("downloadvolumefactor")
            uploadvolumefactor = round(float(uv), 1) if uv not in (None, "") else 1.0
            downloadvolumefactor = round(float(dv), 1) if dv not in (None, "") else 1.0
            # 公开站(BT站)无魔力/分享率系统，种子均为免费
            if item.get("_indexer_public", False):
                downloadvolumefactor = 0.0
            enclosure = item.get("enclosure")
            cache_key = BatchIdentifier.build_cache_key(meta_info, torrent_name)
            indexer_name = cand.indexer_name
            indexer_order = cand.indexer_order

            if cand.identity_anchored:
                media_info = cand.media_info
                log.info(
                    f"[ResultFilter]{torrent_name} identity_anchored=True, merged_media_info: "
                    f"tmdb_id={media_info.tmdb_id}, type={media_info.type}, "
                    f"season={media_info.begin_season}, episode={media_info.begin_episode}"
                )
            elif not cache_key:
                log.warn(f"[ResultFilter]{torrent_name} 无法构建缓存键")
                stats.index_error += 1
                continue
            else:
                cached_info = media_ident_cache.get(cache_key)
                # 深拷贝：同组候选共享缓存对象，直接引用会导致
                # 判重塌缩（每组只剩一条）及 torrent_info 互相覆盖
                media_info = cached_info.model_copy(deep=True) if cached_info is not None else None
                if media_info is not None:
                    log.info(
                        f"[ResultFilter]{torrent_name} 从缓存获取: {cache_key}, "
                        f"tmdb_id={media_info.tmdb_id}, tmdb_info={media_info.provider_data is not None}"
                    )

                if not media_info:
                    log.warn(f"[ResultFilter]{torrent_name} ({cache_key}) 识别媒体信息出错！")
                    stats.index_error += 1
                    continue

                if not media_info.provider_data:
                    # 低置信（仅有中文名）且 TMDB 未识别 → 拒绝，不用回退
                    if not meta_info.en_name and meta_info.cn_name:
                        log.info(f"[ResultFilter]{torrent_name} ({cache_key}) 仅中文名低置信匹配 + TMDB 未识别，拒绝")
                        stats.index_match_fail += 1
                        continue
                    if (
                        match_media
                        and self._type_compatible(meta_info.type, match_media.type)
                        and self.quick_name_match(meta_info, match_media)
                    ):
                        log.info(
                            f"[ResultFilter]{torrent_name} ({cache_key}) 未匹配到TMDB，"
                            f"回退使用搜索媒体信息: {match_media.get_name()}"
                        )
                        media_info = self._media.merge_media_info(media_info, match_media)
                    else:
                        qnm = self.quick_name_match(meta_info, match_media) if match_media else False
                        log.info(
                            f"[ResultFilter]{torrent_name} ({cache_key}) 识别为 {media_info.get_name()} "
                            f"未匹配到媒体信息, quick_name_match={qnm}"
                        )
                        get_miss_collector().record(indexer_name, torrent_name, "tmdb_no_match")
                        stats.index_match_fail += 1
                        continue
                elif self._use_target_matcher():
                    # ADR-014 P3：TargetMatcher 统一判等（ID 判等 + edition 距离，可解释）
                    if match_media is None:
                        stats.index_match_fail += 1
                        continue
                    result = get_target_matcher().match(media_info, match_media)
                    if not result.matched:
                        log.info(f"[ResultFilter]{torrent_name} ({cache_key}) {result.reason}")
                        stats.index_match_fail += 1
                        continue
                    media_info = self._media.merge_media_info(media_info, match_media)
                elif match_media is None:
                    stats.index_match_fail += 1
                    continue
                elif str(media_info.tmdb_id) != str(match_media.tmdb_id):
                    media_type_str = media_info.type.value if media_info.type else "Unknown"
                    match_type_str = match_media.type.value if match_media.type else "Unknown"
                    log.info(
                        f"[ResultFilter]{torrent_name} ({cache_key}) 识别为 "
                        f"{media_type_str}/{media_info.get_title_string()}/{media_info.tmdb_id} "
                        f"与 {match_type_str}/{match_media.get_title_string()}/{match_media.tmdb_id} 不匹配"
                    )
                    stats.index_match_fail += 1
                    continue
                else:
                    media_info = self._media.merge_media_info(media_info, match_media)

            # 季集和种子标题属于单条结果；身份缓存只提供作品级元数据。
            media_info = self._apply_parsed_season_episode(media_info, meta_info)
            if meta_info.org_string:
                media_info.org_string = meta_info.org_string

            if (
                filter_args.get("type") == ProviderMediaType.MOVIE
                and match_media is not None
                and not str(media_info.year).isdigit()
                # identity_anchored 表示已由内容编号/外部身份锚定；编号本身足够唯一，
                # 不应用“无年份+系列前缀”规则误杀只有编号、没有年份的标题。
                and not self._allow_without_year(cand, torrent_name, match_media)
            ):
                log.info(f"[ResultFilter]{torrent_name} 无年份且标题只命中系列前缀，不匹配 {match_media.year} 年的电影")
                stats.index_rule_fail += 1
                continue

            if filter_args.get("type"):
                if (
                    filter_args.get("type") == ProviderMediaType.SERIES and media_info.type == ProviderMediaType.MOVIE
                ) or (
                    filter_args.get("type") == ProviderMediaType.MOVIE and media_info.type == ProviderMediaType.SERIES
                ):
                    display_name = cache_key if not cand.identity_anchored else torrent_name
                    log.info(
                        f"[ResultFilter]{display_name} 是 {media_info.type.value}/"
                        f"{media_info.tmdb_id}，不是 {filter_args.get('type').value}"
                    )
                    stats.index_rule_fail += 1
                    continue

            display_name = cache_key if not cand.identity_anchored else torrent_name
            if match_media is not None and match_media.over_edition:
                if media_info.type != ProviderMediaType.MOVIE and media_info.get_episode_list():
                    log.info(
                        f"[ResultFilter]"
                        f"{media_info.get_title_string()}{media_info.get_season_string()} "
                        f"正在洗版，过滤掉季集不完整的资源：{display_name} {description}"
                    )
                    continue
                if match_media.res_order and int(res_order) <= int(match_media.res_order):
                    log.info(
                        f"[ResultFilter]"
                        f"{media_info.get_title_string()}{media_info.get_season_string()} "
                        f"正在洗版，已洗版优先级：{100 - int(match_media.res_order)}，"
                        f"当前资源优先级：{100 - int(res_order)}，"
                        f"跳过低优先级或同优先级资源：{display_name}"
                    )
                    continue

            filter_seasons = filter_args.get("season") or []
            if (
                2 in filter_seasons
                and str(getattr(media_info, "begin_season", "")) == "1"
                and self._is_second_season_title(torrent_name)
            ):
                # 解析器把“Edgerunners 2 / 第二季”识别成 S01，按标题标记归一到 S02
                media_info.begin_season = 2
            sey_match = self._engine.is_torrent_match_sey(
                media_info, filter_args.get("season"), filter_args.get("episode"), filter_args.get("year")
            )
            if cand.identity_anchored and match_media:
                # 锚点身份负责匹配；TMDB 只回填补充字段/结构，不参与本结果的判定
                media_info.anchor_provider = match_media.anchor_provider
                media_info.anchor_external_id = match_media.anchor_external_id
                media_info.identity_id = match_media.identity_id
                media_info.content_profile = match_media.content_profile
                if str(getattr(match_media, "tmdb_id", "") or "").isdigit():
                    media_info.tmdb_id = match_media.tmdb_id
                    media_info.provider_data = match_media.provider_data
                if not media_info.poster_path:
                    media_info.poster_path = match_media.poster_path
                if not media_info.backdrop_path:
                    media_info.backdrop_path = match_media.backdrop_path

            if not sey_match:
                media_type_str = media_info.type.value if media_info.type else "Unknown"
                log.info(
                    f"[ResultFilter]{display_name} 识别为 {media_type_str}/"
                    f"{media_info.get_title_string()}/{media_info.get_season_episode_string()} "
                    f"不匹配季/集/年份 ("
                    f"filter_season={filter_args.get('season')}, "
                    f"filter_episode={filter_args.get('episode')}, "
                    f"filter_year={filter_args.get('year')}, "
                    f"media_season={media_info.get_season_list()}, "
                    f"media_episode={media_info.get_episode_list()}, "
                    f"media_year={media_info.year})"
                )
                stats.index_match_fail += 1
                continue

            if match_media:
                if not media_info.title:
                    media_info.title = match_media.title
                if not media_info.cn_name:
                    media_info.cn_name = match_media.cn_name
                if not media_info.original_title:
                    media_info.original_title = match_media.original_title
            log.info(
                f"[ResultFilter]{display_name} {description} 识别为 {media_info.get_title_string()} "
                f"{media_info.get_season_episode_string()} 匹配成功"
            )
            if 0.0 < getattr(media_info, "confidence", 0.0) < _LOW_CONFIDENCE_WARN:
                log.warn(
                    f"[ResultFilter]{display_name} 低置信命中 confidence={media_info.confidence:.2f} "
                    f"（canary：观察学成别名/边缘评分的可靠性）"
                )
            # 只订阅免费：download_volume_factor==0 视为免费(free/2xfree)
            if filter_args.get("free") and downloadvolumefactor != 0.0:
                log.info(f"[ResultFilter]{display_name} 非免费种子(dl_factor={downloadvolumefactor})，仅订阅免费，跳过")
                stats.index_rule_fail += 1
                continue
            media_info.set_torrent_info(
                site=indexer_name,
                site_order=indexer_order,
                enclosure=enclosure,
                res_order=res_order,
                filter_rule=filter_args.get("rule"),
                size=size,
                seeders=seeders,
                peers=peers,
                description=description,
                page_url=page_url,
                upload_volume_factor=uploadvolumefactor,
                download_volume_factor=downloadvolumefactor,
            )
            if match_media is not None and getattr(match_media, "series_key", None):
                media_info.series_key = match_media.series_key
            if media_info not in ret_array:
                stats.index_sucess += 1
                ret_array.append(media_info)
            else:
                stats.index_rule_fail += 1
        return ret_array, stats
