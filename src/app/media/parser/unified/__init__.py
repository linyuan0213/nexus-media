"""统一解析引擎主入口"""

from __future__ import annotations

from typing import Any

from app.domain.media_types import ProviderMediaType
from app.media.metadata.matching import MatchChain
from app.media.metadata.parsing import ParserChain
from app.media.parser.base import BaseParser, ParserResult
from app.media.parser.unified.title_model_stage import TitleModelStage
from title_model_runner.runner import TitleModelRunner

from .match_profiles import ensure_builtin_match_profiles
from .name_extractor import clean_names, extract_name
from .preprocessor import prepare_title
from .rules import get_rule_engine
from .type_inferrer import infer_type
from .types import ParseContext


class UnifiedParser(BaseParser):
    """统一标题解析器 — 插件画像 → 本地模型 → 规则兜底."""

    def __init__(
        self,
        match_chain: MatchChain | None = None,
        parser_chain: ParserChain | None = None,
        title_model_runner: TitleModelRunner | None = None,
    ) -> None:
        self._engine = get_rule_engine()
        ensure_builtin_match_profiles()
        self._match_chain = match_chain or MatchChain()
        self._parser_chain = parser_chain or ParserChain()
        self._title_model = TitleModelStage(title_model_runner) if title_model_runner is not None else None

    @property
    def title_model_available(self) -> bool:
        return self._title_model is not None and self._title_model.available

    def close(self) -> None:
        if self._title_model is not None:
            self._title_model.close()

    def parse(self, title: str, subtitle: str = "") -> ParserResult | None:
        if not title:
            return None

        # 插件 ParserProfile 优先级最高，命中后直接短路
        profile_result = self._parser_chain.extract(title, subtitle)
        if profile_result is not None:
            return profile_result

        model = self._title_model
        if model is None or not model.available:
            return self._parse_rule_pipeline(title, subtitle)

        # 标题模型先产生主结果；规则结果仅用于缺失字段补齐与诊断对照
        model_result = model.model_result(title)
        rule_result = self._parse_rule_pipeline(title, subtitle)
        return model.merge(title, model_result, rule_result)

    def parse_with_diagnostics(
        self, title: str, subtitle: str = ""
    ) -> tuple[ParserResult | None, dict[str, Any] | None]:
        if not title:
            return None, None

        profile_result = self._parser_chain.extract(title, subtitle)
        if profile_result is not None:
            return profile_result, None

        model = self._title_model
        if model is None or not model.available:
            return self._parse_rule_pipeline(title, subtitle), None

        model_result = model.model_result(title)
        rule_result = self._parse_rule_pipeline(title, subtitle)
        merged = model.merge(title, model_result, rule_result)
        return merged, model.diagnostics(rule_result, model_result, merged)

    def parse_batch(self, titles: list[str]) -> list[ParserResult | None]:
        if not titles:
            return []
        results: list[ParserResult | None] = [None] * len(titles)
        pending: list[int] = []
        for index, title in enumerate(titles):
            if not title:
                continue
            profile_result = self._parser_chain.extract(title)
            if profile_result is not None:
                results[index] = profile_result
            else:
                pending.append(index)

        if not pending:
            return results

        model = self._title_model
        if model is None or not model.available:
            for index in pending:
                results[index] = self._parse_rule_pipeline(titles[index])
            return results

        pending_titles = [titles[index] for index in pending]
        model_results = model.model_results(pending_titles)
        for index, model_result in zip(pending, model_results):
            rule_result = self._parse_rule_pipeline(titles[index])
            results[index] = model.merge(titles[index], model_result, rule_result)
        return results

    def parse_batch_with_diagnostics(
        self, titles: list[str]
    ) -> list[tuple[ParserResult | None, dict[str, Any] | None]]:
        if not titles:
            return []
        results: list[tuple[ParserResult | None, dict[str, Any] | None]] = [(None, None) for _ in titles]
        pending: list[int] = []
        for index, title in enumerate(titles):
            if not title:
                continue
            profile_result = self._parser_chain.extract(title)
            if profile_result is not None:
                results[index] = (profile_result, None)
            else:
                pending.append(index)

        if not pending:
            return results

        model = self._title_model
        if model is None or not model.available:
            for index in pending:
                results[index] = (self._parse_rule_pipeline(titles[index]), None)
            return results

        pending_titles = [titles[index] for index in pending]
        model_results = model.model_results(pending_titles)
        for index, model_result in zip(pending, model_results):
            rule_result = self._parse_rule_pipeline(titles[index])
            merged = model.merge(titles[index], model_result, rule_result)
            results[index] = (merged, model.diagnostics(rule_result, model_result, merged))
        return results

    def _parse_rule_pipeline(self, title: str, subtitle: str = "") -> ParserResult | None:
        if not title:
            return None

        # Phase 1: 预处理
        prepared = prepare_title(title)

        # Phase 2: 元素提取
        ctx = ParseContext(text=prepared)
        self._engine.apply(ctx)

        # Phase 3: 名称提取
        extract_name(ctx, title)
        clean_names(ctx)

        # Phase 4: 类型推断：插件 MatchProfile 高置信度优先，否则走旧规则
        detection = self._match_chain.detect(ctx) if self._match_chain else None
        media_type = detection.base_media_type if detection and detection.base_media_type else infer_type(ctx)
        content_profile = detection.content_profile if detection else "default"

        # Phase 5: 组装结果
        return self._build_result(ctx, media_type, title, content_profile=content_profile, detection=detection)

    def _build_result(
        self,
        ctx: ParseContext,
        media_type: ProviderMediaType,
        original: str,
        *,
        content_profile: str = "",
        detection=None,
    ) -> ParserResult:
        confidence = self._calculate_confidence(ctx)
        season, end_season = self._to_int_pair(ctx.season)
        episode, end_episode = self._to_int_pair(ctx.episode)

        return ParserResult(
            title_en=ctx.en_name,
            title_cn=ctx.cn_name,
            year=ctx.year,
            season=season,
            end_season=end_season,
            episode=episode,
            end_episode=end_episode,
            resource_pix=ctx.resolution,
            resource_type=ctx.source,
            video_encode=ctx.video_codec,
            audio_encode=ctx.audio_codec,
            resource_team=ctx.resource_team or ctx.release_group,
            type=media_type,
            confidence=confidence,
            org_string=original,
            content_profile=content_profile or ("anime" if media_type == ProviderMediaType.ANIME else "default"),
            anchor_provider=getattr(getattr(detection, "anchor_hint", None), "provider", None),
            anchor_external_id=getattr(getattr(detection, "anchor_hint", None), "external_id", None),
        )

    def _calculate_confidence(self, ctx: ParseContext) -> float:
        if not ctx.elements:
            return 0.3
        total = sum(e.confidence for e in ctx.elements)
        avg = total / len(ctx.elements)
        # 有名称时提升置信度
        if ctx.cn_name or ctx.en_name:
            avg = min(avg + 0.1, 0.98)
        return round(avg, 2)

    def _to_int_pair(self, value: int | list[int] | None) -> tuple[int | None, int | None]:
        if value is None:
            return None, None
        if isinstance(value, list):
            if len(value) == 1:
                return value[0], None
            return value[0], value[-1]
        return value, None
