"""MediaService.identify_batch 键一致性回归测试。

去重键（步骤2）与组装键（步骤4）必须使用同一 _norm_name 归一化，
否则英文标题（大小写/分隔符变化）lookup 结果无法映射回条目。
"""

from typing import Any, cast
from unittest.mock import MagicMock

from app.domain.media_types import ProviderMediaType
from app.media.lookup.base import LookupResult
from app.media.parser.base import ParserResult
from app.media.parser.unified import UnifiedParser
from app.media.service import MediaService


def _noop_apply_words(title: str, subtitle: str) -> tuple[str, str]:
    return title, subtitle


def _noop_post_process(parsed, title: str, subtitle: str) -> ParserResult | None:
    return parsed


def _service(lookup_result, parser=None):
    svc = MediaService.__new__(MediaService)
    svc._llm_recognizer = MagicMock(ready=False)
    svc._llm_primary = False
    svc._parser = parser or UnifiedParser()
    svc._lookup = MagicMock()
    svc._lookup.lookup.return_value = lookup_result
    svc._apply_words = _noop_apply_words  # type: ignore[assignment]
    svc._post_process = _noop_post_process  # type: ignore[assignment]
    svc._episode_mapping_enabled = False
    return svc


class TestIdentifyBatchKeyConsistency:
    def test_english_title_maps_back(self):
        """英文标题：去重/组装键归一化一致 → lookup 结果正确映射（回归 _norm_name bug）"""
        svc = _service(LookupResult(tmdb_id=872585, title="奥本海默", provider_media_type=ProviderMediaType.MOVIE))

        results = svc.identify_batch([{"title": "Oppenheimer 2023 2160p UHD BluRay"}])

        info = results[0]
        assert info.tmdb_id == 872585
        assert info.title == "奥本海默"
        assert info.metadata_ref == "tmdb:872585"
        assert info.provider == "tmdb"

    def test_attaches_canonical_identity_from_metadata_gateway(self):
        """批量识别应通过 MetadataGateway 把 provider ref 解析为规范 identity_id."""
        svc = _service(LookupResult(tmdb_id=313346, title="目标剧集", provider_media_type=ProviderMediaType.SERIES))
        svc._metadata_gateway = MagicMock()
        svc._metadata_gateway.find_identity_id.return_value = "01M5Z3XNFMAB7F6X1ASNVV5Z5B"

        info = svc.identify_batch([{"title": "Target Show 2026 S01E12 1080p WEB-DL"}])[0]

        assert info.identity_id == "01M5Z3XNFMAB7F6X1ASNVV5Z5B"
        assert info.metadata_ref == "tmdb:313346"
        svc._metadata_gateway.find_identity_id.assert_called_once_with(
            "tmdb", "313346", media_type=ProviderMediaType.SERIES
        )

    def test_parse_batch_skips_tmdb_and_returns_parsed_info(self):
        """多源 RSS 轮询只解析标题，不触发任何 provider lookup."""
        svc = _service(LookupResult(tmdb_id=872585, title="奥本海默", provider_media_type=ProviderMediaType.MOVIE))

        info = svc.parse_batch([{"title": "Oppenheimer 2023 2160p UHD BluRay"}])[0]

        assert cast(Any, svc._lookup).lookup.call_count == 0
        assert not info.tmdb_id
        assert info.org_string == "Oppenheimer 2023 2160p UHD BluRay"

    def test_dotted_english_title_maps_back(self):
        """点号分隔英文标题：归一化后 key 一致 → 正常映射"""
        svc = _service(LookupResult(tmdb_id=693134, title="沙丘2", provider_media_type=ProviderMediaType.MOVIE))

        results = svc.identify_batch([{"title": "Dune.Part.Two.2024.1080p.BluRay"}])

        assert results[0].tmdb_id == 693134

    def test_chinese_title_maps_back(self):
        """中文标题回归：大小写无关归一化不影响中文名映射"""
        svc = _service(LookupResult(tmdb_id=842675, title="流浪地球2", provider_media_type=ProviderMediaType.MOVIE))

        results = svc.identify_batch([{"title": "流浪地球2 2023 4K HDR"}])

        assert results[0].tmdb_id == 842675

    def test_missing_lookup_keeps_zero(self):
        """lookup 未命中 → tmdb_id 保持 0（组装不产生误配）"""
        svc = _service(None)

        results = svc.identify_batch([{"title": "完全不存在的作品标题 XYZ 1080p"}])

        assert results[0].tmdb_id == 0


class TestIdentifyBatchAnimePromotion:
    """批量识别必须按 TMDB genre 16 提升为动漫（此前只走 tv）."""

    def test_anime_genre_promotes_to_anime(self):
        svc = _service(
            LookupResult(
                tmdb_id=258348,
                title="克雷瓦提斯",
                provider_media_type=ProviderMediaType.SERIES,
                genres=[{"id": 16, "name": "Animation"}],
            )
        )

        info = svc.identify_batch([{"title": "Clevatess 2025 S01E01 1080p WEB-DL"}])[0]

        assert info.type == ProviderMediaType.ANIME

    def test_non_anime_genre_stays_tv(self):
        svc = _service(
            LookupResult(
                tmdb_id=1,
                title="普通剧集",
                provider_media_type=ProviderMediaType.SERIES,
                genres=[{"id": 35, "name": "Comedy"}],
            )
        )

        info = svc.identify_batch([{"title": "Some Show 2025 S01E01 1080p WEB-DL"}])[0]

        assert info.type == ProviderMediaType.SERIES
