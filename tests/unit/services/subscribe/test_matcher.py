"""SubscribeMatcher 单元测试."""

from unittest.mock import MagicMock

import pytest

from app.domain.media_types import ProviderMediaType
from app.media.identity.matcher import TargetMatcher
from app.services.subscribe.matcher import SubscribeMatcher


def _make_media_info(mtype, title, year, tmdb_id=None):
    media_info = MagicMock()
    media_info.type = mtype
    media_info.title = title
    media_info.year = year
    media_info.tmdb_id = tmdb_id
    media_info.metadata_ref = None
    media_info.identity_id = None
    media_info.anchor_provider = None
    media_info.anchor_external_id = None
    media_info.cn_name = None
    media_info.en_name = None
    media_info.original_title = None
    media_info.aliases = []
    media_info.rev_string = title
    media_info.org_string = f"{title} {year}"
    media_info.get_name.return_value = title
    media_info.get_title_string.return_value = title
    media_info.get_season_string.return_value = "S01"
    media_info.get_season_episode_string.return_value = "S01 E01"
    media_info.site = "test_site"
    media_info.subtitle = ""
    return media_info


@pytest.fixture
def matcher():
    return SubscribeMatcher()


class TestSubscribeMatcher:
    def test_movie_torrent_does_not_match_tv_subscription(self, matcher):
        """电影种子不应匹配电视剧订阅."""
        media_info = _make_media_info(ProviderMediaType.MOVIE, "攻壳机动队", "1995")
        rss_tvs = {
            1: {
                "name": "攻壳机动队",
                "year": "2026",
                "season": "S01",
                "tmdbid": None,
                "fuzzy_match": False,
            }
        }

        match_flag, match_msg, match_info = matcher.match(
            media_info=media_info,
            rss_movies={},
            rss_tvs=rss_tvs,
            site_id="test_site",
            site_filter_rule=None,
            site_cookie="",
            site_parse=False,
            site_ua="",
            site_headers={},
            site_proxy=False,
        )
        assert match_flag is False

    def test_tv_torrent_matches_tv_subscription(self, matcher):
        """电视剧种子应匹配同名同年份电视剧订阅."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "攻壳机动队", "2026")
        rss_tvs = {
            1: {
                "name": "攻壳机动队",
                "year": "2026",
                "season": "S01",
                "tmdbid": None,
                "fuzzy_match": False,
            }
        }

        match_flag, match_msg, match_info = matcher.match(
            media_info=media_info,
            rss_movies={},
            rss_tvs=rss_tvs,
            site_id="test_site",
            site_filter_rule=None,
            site_cookie="",
            site_parse=False,
            site_ua="",
            site_headers={},
            site_proxy=False,
        )
        assert match_flag is True
        assert match_info["name"] == "攻壳机动队"

    def test_anime_torrent_matches_tv_subscription(self, matcher):
        """动漫种子应匹配电视剧订阅."""
        media_info = _make_media_info(ProviderMediaType.ANIME, "攻壳机动队", "2026")
        rss_tvs = {
            1: {
                "name": "攻壳机动队",
                "year": "2026",
                "season": "S01",
                "tmdbid": None,
                "fuzzy_match": False,
            }
        }

        match_flag, match_msg, match_info = matcher.match(
            media_info=media_info,
            rss_movies={},
            rss_tvs=rss_tvs,
            site_id="test_site",
            site_filter_rule=None,
            site_cookie="",
            site_parse=False,
            site_ua="",
            site_headers={},
            site_proxy=False,
        )
        assert match_flag is True
        assert match_info["name"] == "攻壳机动队"

    def test_movie_torrent_matches_movie_subscription(self, matcher):
        """电影种子应匹配电影订阅."""
        media_info = _make_media_info(ProviderMediaType.MOVIE, "攻壳机动队", "1995")
        rss_movies = {
            1: {
                "name": "攻壳机动队",
                "year": "1995",
                "tmdbid": None,
                "fuzzy_match": False,
            }
        }

        match_flag, match_msg, match_info = matcher.match(
            media_info=media_info,
            rss_movies=rss_movies,
            rss_tvs={},
            site_id="test_site",
            site_filter_rule=None,
            site_cookie="",
            site_parse=False,
            site_ua="",
            site_headers={},
            site_proxy=False,
        )
        assert match_flag is True
        assert match_info["name"] == "攻壳机动队"

    def test_tv_torrent_does_not_match_movie_subscription(self, matcher):
        """电视剧种子不应匹配电影订阅."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "攻壳机动队", "2026")
        rss_movies = {
            1: {
                "name": "攻壳机动队",
                "year": "1995",
                "tmdbid": None,
                "fuzzy_match": False,
            }
        }

        match_flag, match_msg, match_info = matcher.match(
            media_info=media_info,
            rss_movies=rss_movies,
            rss_tvs={},
            site_id="test_site",
            site_filter_rule=None,
            site_cookie="",
            site_parse=False,
            site_ua="",
            site_headers={},
            site_proxy=False,
        )
        assert match_flag is False

    def test_year_mismatch_blocks_fuzzy_match(self, matcher):
        media_info = _make_media_info(ProviderMediaType.MOVIE, "Ghost in the Shell", "1995")
        rss_movies = {1: {"name": "Ghost in the Shell", "year": "2026", "tmdbid": "255358", "fuzzy_match": True}}
        match_flag, _, _ = matcher.match(media_info, rss_movies, {}, "test_site", None, "", False, "", {}, False)
        assert match_flag is False

    def test_torrent_metadata_not_mutated_after_match(self, matcher):
        media_info = _make_media_info(ProviderMediaType.SERIES, "Ghost In The Shell", "2026", tmdb_id=0)
        rss_tvs = {1: {"name": "攻壳机动队", "year": "2026", "season": "S01", "tmdbid": "255358", "fuzzy_match": False}}
        o_title, o_year, o_type, o_tmdb = media_info.title, media_info.year, media_info.type, media_info.tmdb_id
        matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
        assert media_info.title == o_title
        assert media_info.year == o_year
        assert media_info.type == o_type
        assert media_info.tmdb_id == o_tmdb


def _unified_target_matcher(works=None):
    index = MagicMock()
    if works:
        index.get_work.side_effect = lambda source, wid: works.get(wid)
    return TargetMatcher(graph=MagicMock(), index=index)


class TestUnifiedMatching:
    """ADR-014 P3：target_matcher 开启后订阅匹配走统一身份判等"""

    @pytest.fixture
    def matcher(self):
        return SubscribeMatcher()

    def test_same_tmdb_matches(self, matcher):
        """无规范身份的旧订阅仍按 tmdb_id 兼容命中."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "Ghost In The Shell", "2026", tmdb_id=255358)
        rss_tvs = {1: {"name": "攻壳机动队", "year": "2026", "season": "S01", "tmdbid": "255358", "fuzzy_match": False}}
        match_flag, match_msg, match_info = matcher.match(
            media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False
        )
        assert match_flag is True
        assert match_info["name"] == "攻壳机动队"

    def test_subscription_identity_matches_resolved_media_identity(self, matcher):
        """RSS 识别结果携带规范 identity_id 时直接命中订阅."""
        media_info = _make_media_info(
            ProviderMediaType.ANIME,
            "被放逐的作弊赋予魔术师享受随心所欲的第二人生。",
            "2026",
            tmdb_id=313346,
        )
        media_info.identity_id = "01M5Z3XNFMAB7F6X1ASNVV5Z5B"
        rss_tvs = {
            40: {
                "id": 40,
                "name": "被放逐的作弊赋予魔术师享受随心所欲的第二人生。",
                "year": "2026",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "01M5Z3XNFMAB7F6X1ASNVV5Z5B",
                "anchor_provider": "tmdb",
                "anchor_external_id": "313346",
                "metadata_ref": "id:01M5Z3XNFMAB7F6X1ASNVV5Z5B",
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, match_msg, match_info = matcher.match(
            media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False
        )

        assert match_flag is True
        assert match_info["id"] == 40
        assert any("匹配订阅成功" in msg for msg in match_msg)

    def test_different_canonical_identity_rejected_even_with_same_tmdb(self, matcher):
        """两侧都有规范身份时必须按 identity_id 判等，TMDB 不能覆盖冲突."""
        media_info = _make_media_info(ProviderMediaType.ANIME, "Same Show", "2026", tmdb_id=313346)
        media_info.identity_id = "DIFFERENT-IDENTITY"
        rss_tvs = {
            40: {
                "id": 40,
                "name": "同名订阅",
                "year": "2026",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "01M5Z3XNFMAB7F6X1ASNVV5Z5B",
                "anchor_provider": "tmdb",
                "anchor_external_id": "313346",
                "metadata_ref": "id:01M5Z3XNFMAB7F6X1ASNVV5Z5B",
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is False

    def test_tmdb_is_compatibility_fallback_when_media_identity_unresolved(self, matcher):
        """仅当识别结果无法解析规范身份时，旧 tmdb 锚点才作为兼容回退."""
        media_info = _make_media_info(ProviderMediaType.ANIME, "Same Show", "2026", tmdb_id=313346)
        rss_tvs = {
            40: {
                "id": 40,
                "name": "同名订阅",
                "year": "2026",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "01M5Z3XNFMAB7F6X1ASNVV5Z5B",
                "anchor_provider": "tmdb",
                "anchor_external_id": "313346",
                "metadata_ref": "id:01M5Z3XNFMAB7F6X1ASNVV5Z5B",
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, _, match_info = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is True
        assert match_info["id"] == 40

    def test_different_tmdb_rejected(self, matcher):
        """不同 tmdb_id 且无 franchise 关系 → 拒绝"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "Ghost In The Shell", "2026", tmdb_id=62070)
        rss_tvs = {1: {"name": "攻壳机动队", "year": "2026", "season": "S01", "tmdbid": "255358", "fuzzy_match": False}}
        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
        assert match_flag is False

    def test_same_franchise_different_edition_rejected(self, matcher):
        """同 franchise 不同 edition（SAC_2045 vs 2026 新剧）→ 可解释拒绝"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "Ghost In The Shell SAC_2045", "2020", tmdb_id=62070)
        rss_tvs = {1: {"name": "攻壳机动队", "year": "2026", "season": "S01", "tmdbid": "255358", "fuzzy_match": False}}
        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
        assert match_flag is False


class TestMultiSourceMatching:
    """多源 RSS 匹配：订阅按自身 provider 的标题/别名匹配，不要求跨源身份关联."""

    def test_douban_subscription_matches_media_by_own_alias(self, matcher):
        media_info = _make_media_info(
            ProviderMediaType.SERIES,
            "The Laid-Off Cheat-Granting Mage Enjoys a Second Lease on Life",
            "2026",
            tmdb_id=313346,
        )
        media_info.identity_id = "TMDB-IDENTITY"
        media_info.metadata_ref = "tmdb:313346"
        title = "被放逐的作弊赋予魔术师享受随心所欲的第二人生。"
        rss_tvs = {
            40: {
                "id": 40,
                "name": title,
                "year": "2026",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "DOUBAN-IDENTITY",
                "anchor_provider": "douban",
                "anchor_external_id": "36000001",
                "metadata_ref": "id:DOUBAN-IDENTITY",
                "aliases": ["The Laid-Off Cheat-Granting Mage Enjoys a Second Lease on Life"],
                "fuzzy_match": False,
                "rss_sites": None,
                "content_profile": "anime",
                "type": "anime",
            }
        }

        match_flag, _, match_info = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is True
        assert match_info["id"] == 40
        assert media_info.title == title

    def test_bangumi_subscription_matches_parse_only_media(self, matcher):
        media_info = _make_media_info(ProviderMediaType.SERIES, "药屋少女的呢喃", "2026")
        rss_tvs = {
            41: {
                "id": 41,
                "name": "药屋少女的呢喃",
                "year": "2023",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "BANGUMI-IDENTITY",
                "anchor_provider": "bangumi",
                "anchor_external_id": "486347",
                "metadata_ref": "id:BANGUMI-IDENTITY",
                "aliases": [],
                "fuzzy_match": False,
                "rss_sites": None,
                "content_profile": "anime",
                "type": "anime",
            }
        }

        match_flag, _, match_info = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is True
        assert match_info["id"] == 41

    def test_tmdb_subscription_matches_parse_only_media_by_alias(self, matcher):
        """TMDB 订阅同样不需要 RSS 阶段调用 TMDB，可按自身标题/别名匹配."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "The Show", "2026")
        rss_tvs = {
            43: {
                "id": 43,
                "name": "The Show",
                "year": "2020",
                "season": "S01",
                "tmdbid": "313346",
                "identity_id": "TMDB-IDENTITY",
                "anchor_provider": "tmdb",
                "anchor_external_id": "313346",
                "metadata_ref": "id:TMDB-IDENTITY",
                "aliases": [],
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, _, match_info = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is True
        assert match_info["id"] == 43

    def test_tmdb_subscription_matches_douban_identity_by_alias(self, matcher):
        """TMDB 与其他来源平等：来源不同且无跨源关联时，也可按订阅自身别名匹配."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "The Show", "2026")
        media_info.identity_id = "DOUBAN-IDENTITY"
        media_info.metadata_ref = "douban:36000001"
        rss_tvs = {
            44: {
                "id": 44,
                "name": "The Show",
                "year": "2026",
                "season": "S01",
                "tmdbid": "313346",
                "identity_id": "TMDB-IDENTITY",
                "anchor_provider": "tmdb",
                "anchor_external_id": "313346",
                "metadata_ref": "id:TMDB-IDENTITY",
                "aliases": [],
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, _, match_info = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is True
        assert match_info["id"] == 44

    def test_short_media_title_does_not_match_longer_subscription_alias(self, matcher):
        """短标题不能被长订阅名的包含关系误命中."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "The", "2026")
        rss_tvs = {
            45: {
                "id": 45,
                "name": "The Office",
                "year": "2026",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "BANGUMI-OFFICE",
                "anchor_provider": "bangumi",
                "anchor_external_id": "1",
                "metadata_ref": "id:BANGUMI-OFFICE",
                "aliases": ["The Office"],
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is False

    def test_same_provider_different_refs_rejected_despite_same_title(self, matcher):
        media_info = _make_media_info(ProviderMediaType.SERIES, "Same Show", "2026", tmdb_id=999)
        media_info.identity_id = "TMDB-IDENTITY-B"
        media_info.metadata_ref = "tmdb:999"
        rss_tvs = {
            42: {
                "id": 42,
                "name": "Same Show",
                "year": "2026",
                "season": "S01",
                "tmdbid": "",
                "identity_id": "TMDB-IDENTITY-A",
                "anchor_provider": "tmdb",
                "anchor_external_id": "111",
                "metadata_ref": "id:TMDB-IDENTITY-A",
                "aliases": ["Same Show"],
                "fuzzy_match": False,
                "rss_sites": None,
            }
        }

        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "M-Team", None, "", False, "", {}, False)

        assert match_flag is False


class TestFuzzyNameMatch:
    """fuzzy 分支：规范化子串匹配替代裸 re.search"""

    def test_regex_metachar_treated_as_literal(self, matcher):
        """订阅名含正则元字符 → 按字面子串匹配，不当作正则"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "攻壳机动队", "2026")
        rss_tvs = {
            1: {"name": "攻壳机动队(2026)", "year": "2026", "season": "S01", "tmdbid": None, "fuzzy_match": True}
        }
        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
        assert match_flag is True

    def test_punct_differs_still_matches(self, matcher):
        """标点/大小写差异经归一化后仍匹配"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "Ghost.In.The.Shell", "2026")
        rss_tvs = {
            1: {"name": "ghost in the shell", "year": "2026", "season": "S01", "tmdbid": None, "fuzzy_match": True}
        }
        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
        assert match_flag is True

    def test_name_not_in_title_rejected(self, matcher):
        """名称与种子标题无包含关系 → 拒绝"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "Star Wars", "1977")
        rss_tvs = {1: {"name": "攻壳机动队", "year": "2026", "season": "S01", "tmdbid": None, "fuzzy_match": True}}
        match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
        assert match_flag is False


class TestMultiUserFanout:
    """多用户同媒体订阅 fan-out：主匹配 + 兄弟订阅联动记账（ADR-021 5.4）"""

    @staticmethod
    def _tv_sub(sub_id, user_id, **overrides):
        base = {
            "id": sub_id,
            "user_id": user_id,
            "name": "进击的巨人",
            "year": "2013",
            "season": "S01",
            "tmdbid": None,
            "fuzzy_match": False,
            "rss_sites": None,
        }
        base.update(overrides)
        return base

    def _match(self, matcher, media_info, rss_tvs):
        return matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)

    def test_sibling_subscription_attached(self, matcher):
        """同媒体多用户订阅：主匹配携带兄弟订阅 id"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "进击的巨人", "2013")
        rss_tvs = {1: self._tv_sub(1, 1), 2: self._tv_sub(2, 2)}
        match_flag, _, match_info = self._match(matcher, media_info, rss_tvs)
        assert match_flag is True
        assert match_info.get("sibling_rssids") == [2]

    def test_sibling_with_different_quality_not_fanned_out(self, matcher):
        """过滤要求不同的兄弟订阅不联动（避免高要求用户被低清共享副本满足）"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "进击的巨人", "2013")
        rss_tvs = {1: self._tv_sub(1, 1), 2: self._tv_sub(2, 2, filter_pix="4k")}
        match_flag, _, match_info = self._match(matcher, media_info, rss_tvs)
        assert match_flag is True
        assert match_info.get("sibling_rssids") is None

    def test_sibling_with_over_edition_not_fanned_out(self, matcher):
        """开洗版的兄弟订阅不联动（洗版需要后续升级下载）"""
        media_info = _make_media_info(ProviderMediaType.SERIES, "进击的巨人", "2013")
        rss_tvs = {1: self._tv_sub(1, 1), 2: self._tv_sub(2, 2, over_edition=1)}
        match_flag, _, match_info = self._match(matcher, media_info, rss_tvs)
        assert match_flag is True
        assert match_info.get("sibling_rssids") is None

    def test_single_subscription_no_siblings(self, matcher):
        media_info = _make_media_info(ProviderMediaType.SERIES, "进击的巨人", "2013")
        rss_tvs = {1: self._tv_sub(1, 1)}
        match_flag, _, match_info = self._match(matcher, media_info, rss_tvs)
        assert match_flag is True
        assert match_info.get("sibling_rssids") is None

    def test_new_and_legacy_subscription_with_same_provider_ref_share_download(self, matcher):
        """新订阅与同 provider ref 的旧订阅仍应共享一次下载."""
        media_info = _make_media_info(ProviderMediaType.SERIES, "进击的巨人", "2013", tmdb_id=12345)
        rss_tvs = {
            1: self._tv_sub(
                1,
                1,
                identity_id="SUB-IDENTITY",
                anchor_provider="tmdb",
                anchor_external_id="12345",
                metadata_ref="id:SUB-IDENTITY",
            ),
            2: self._tv_sub(2, 2, tmdbid="12345"),
        }

        match_flag, _, match_info = self._match(matcher, media_info, rss_tvs)

        assert match_flag is True
        assert match_info.get("sibling_rssids") == [2]


class TestSubscribeProviderMediaTypePropagation:
    """订阅类型需在匹配阶段透传：动漫订阅→anime，且识别的动漫不被 tv 订阅降级."""

    def _match(self, matcher, media_type, rss_info):
        media_info = _make_media_info(media_type, "克雷瓦提斯", "2025")
        match_flag, _msg, _info = matcher.match(
            media_info=media_info,
            rss_movies={},
            rss_tvs={1: rss_info},
            site_id="test_site",
            site_filter_rule=None,
            site_cookie="",
            site_parse=False,
            site_ua="",
            site_headers={},
            site_proxy=False,
        )
        return match_flag, media_info

    def test_anime_subscription_sets_anime(self, matcher):
        flag, media_info = self._match(
            matcher,
            ProviderMediaType.SERIES,
            {
                "name": "克雷瓦提斯",
                "year": "2025",
                "season": "S01",
                "tmdbid": None,
                "fuzzy_match": False,
                "type": "anime",
            },
        )
        assert flag is True
        assert media_info.type == ProviderMediaType.ANIME

    def test_identified_anime_not_downgraded_by_tv_subscription(self, matcher):
        flag, media_info = self._match(
            matcher,
            ProviderMediaType.ANIME,
            {"name": "克雷瓦提斯", "year": "2025", "season": "S01", "tmdbid": None, "fuzzy_match": False, "type": "tv"},
        )
        assert flag is True
        assert media_info.type == ProviderMediaType.ANIME

    def test_tv_subscription_keeps_tv(self, matcher):
        flag, media_info = self._match(
            matcher,
            ProviderMediaType.SERIES,
            {"name": "克雷瓦提斯", "year": "2025", "season": "S01", "tmdbid": None, "fuzzy_match": False, "type": "tv"},
        )
        assert flag is True
        assert media_info.type == ProviderMediaType.SERIES


def test_tmdb_lookup_failure_falls_back_to_title(matcher):
    """TMDB 未匹配到 id 时，标题/年份一致仍应命中订阅。"""
    media_info = _make_media_info(ProviderMediaType.ANIME, "学生会也有洞！", "2026", tmdb_id=0)
    rss_tvs = {
        1: {
            "name": "学生会也有洞！",
            "year": "2026",
            "season": "S01",
            "tmdbid": "283938",
            "fuzzy_match": False,
        }
    }
    match_flag, _, match_info = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
    assert match_flag is True
    assert match_info["tmdbid"] == "283938"


def test_tmdb_lookup_failure_does_not_match_other_title(matcher):
    media_info = _make_media_info(ProviderMediaType.ANIME, "别的动画", "2026", tmdb_id=0)
    rss_tvs = {
        1: {
            "name": "学生会也有洞！",
            "year": "2026",
            "season": "S01",
            "tmdbid": "283938",
            "fuzzy_match": False,
        }
    }
    match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
    assert match_flag is False


def test_unified_metadata_ref_matches_without_tmdb(matcher):
    media_info = _make_media_info(ProviderMediaType.ANIME, "学生会也有洞！", "2026", tmdb_id=0)
    media_info.metadata_ref = "id:01M69GB47DAN6XX463AZ8XZXP6"
    rss_tvs = {
        1: {
            "name": "学生会也有洞！",
            "year": "2026",
            "season": "S01",
            "tmdbid": "283938",
            "metadata_ref": "id:01M69GB47DAN6XX463AZ8XZXP6",
            "fuzzy_match": False,
        }
    }
    match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
    assert match_flag is True


def test_unified_metadata_ref_conflict_is_rejected(matcher):
    media_info = _make_media_info(ProviderMediaType.ANIME, "学生会也有洞！", "2026", tmdb_id=0)
    media_info.metadata_ref = "id:OTHER"
    rss_tvs = {
        1: {
            "name": "学生会也有洞！",
            "year": "2026",
            "season": "S01",
            "tmdbid": "283938",
            "metadata_ref": "id:01M69GB47DAN6XX463AZ8XZXP6",
            "fuzzy_match": False,
        }
    }
    match_flag, _, _ = matcher.match(media_info, {}, rss_tvs, "test_site", None, "", False, "", {}, False)
    assert match_flag is False
