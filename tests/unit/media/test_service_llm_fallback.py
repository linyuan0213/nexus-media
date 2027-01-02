"""MediaService LLM 主解析失败后的本地回退测试."""

from __future__ import annotations

from types import SimpleNamespace

from app.media import service as media_service_module
from app.media.parser.base import ParserResult
from app.media.parser.unified import UnifiedParser
from app.media.service import MediaService


class _FakeRecognizer:
    ready = True

    def __init__(
        self,
        *,
        single_result: ParserResult | None = None,
        batch_results: list[ParserResult | None] | None = None,
    ) -> None:
        self.single_result = single_result
        self.batch_results = batch_results
        self.single_calls: list[str] = []
        self.batch_calls: list[list[str]] = []

    def parse_title(self, title: str) -> ParserResult | None:
        self.single_calls.append(title)
        return self.single_result

    def parse_titles(self, titles: list[str]) -> list[ParserResult | None]:
        self.batch_calls.append(list(titles))
        if self.batch_results is None:
            return [None for _ in titles]
        return list(self.batch_results)


def _service(recognizer: _FakeRecognizer, *, primary: bool) -> MediaService:
    svc = MediaService.__new__(MediaService)
    svc._parser = UnifiedParser()
    svc._llm_recognizer = recognizer
    svc._llm_primary = primary
    return svc


def test_llm_primary_falls_back_to_local_when_result_is_none():
    recognizer = _FakeRecognizer()
    svc = _service(recognizer, primary=True)

    parsed = svc._parse_with_feedback(
        "Breaking.Bad.S01E05.1080p.BluRay.x264.DTS",
        source="identify",
    )

    assert parsed is not None
    assert parsed.title_en == "Breaking Bad"
    assert parsed.season == 1
    assert parsed.episode == 5
    assert recognizer.single_calls == ["Breaking.Bad.S01E05.1080p.BluRay.x264.DTS"]


def test_llm_primary_batch_falls_back_only_failed_items():
    llm_result = ParserResult(title_en="LLM_TITLE", season=2, episode=9)
    recognizer = _FakeRecognizer(batch_results=[llm_result, None])
    svc = _service(recognizer, primary=True)

    results = svc._parse_batch_with_feedback(
        [
            "LLM.Success.S02E09.1080p.WEB-DL",
            "Breaking.Bad.S01E05.1080p.BluRay.x264.DTS",
        ],
        source="identify_batch",
    )

    assert len(results) == 2
    assert results[0] is llm_result
    assert results[1] is not None
    assert results[1].title_en == "Breaking Bad"
    assert results[1].episode == 5
    assert len(recognizer.batch_calls) == 1
    assert len(recognizer.batch_calls[0]) == 2


def test_local_primary_uses_llm_only_when_local_parser_fails(monkeypatch):
    recognizer = _FakeRecognizer(single_result=ParserResult(title_en="LLM_FALLBACK", episode=4))
    svc = _service(recognizer, primary=False)

    def _no_local_result(title: str, subtitle: str = "") -> tuple[None, None]:
        return None, None

    monkeypatch.setattr(svc._parser, "parse_with_diagnostics", _no_local_result)

    parsed = svc._parse_with_feedback("Unknown.Title", source="identify")

    assert parsed is not None
    assert parsed.title_en == "LLM_FALLBACK"
    assert len(recognizer.single_calls) == 1


def test_llm_primary_mode_tracks_current_agent_config(monkeypatch):
    cfg = {"enabled": False, "media_recognizer_enabled": True}
    recognizer = _FakeRecognizer(single_result=ParserResult(title_en="LLM_PRIMARY"))
    svc = MediaService.__new__(MediaService)
    svc._parser = UnifiedParser()
    svc._llm_recognizer = recognizer
    svc._llm_primary = None
    monkeypatch.setattr(
        media_service_module,
        "settings",
        SimpleNamespace(get=lambda key: cfg if key == "agent" else {}),
    )

    assert not svc._llm_primary_active()
    cfg["enabled"] = True
    assert svc._llm_primary_active()
    parsed = svc._parse_with_feedback("Unknown.Title", source="identify")
    assert parsed is not None
    assert parsed.title_en == "LLM_PRIMARY"
