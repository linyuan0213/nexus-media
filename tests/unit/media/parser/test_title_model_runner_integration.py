"""进程内 ONNX 推理集成测试（无模型环境时跳过）."""

from __future__ import annotations

import pytest

from app.media.parser.unified import UnifiedParser
from title_model_runner.runner import OnnxTitleModelRunner

SAMPLE = "[LoliHouse] 青之箱 第二季 / アオのハコ Season 2 / Ao no Hako - 07 [WebRip 1080p HEVC-10bit AAC]"


def test_real_runner_roundtrip_and_shutdown():
    runner = OnnxTitleModelRunner()
    if not runner.available:
        pytest.skip("推理依赖或模型资产不存在")
    try:
        result = runner.parse(SAMPLE)
        assert result is not None
        assert result["title_variants"]
        assert result["episode_ranges"] == [{"start": 7, "end": 7}]

        batch = runner.parse_batch([SAMPLE, SAMPLE])
        assert len(batch) == 2
        assert all(item is not None for item in batch)

        parser = UnifiedParser(title_model_runner=runner)
        merged = parser.parse(SAMPLE)
        assert merged is not None
        assert merged.title_cn == "青之箱"
        assert merged.title_en is not None
        assert merged.title_en.lower() == "ao no hako"
        assert merged.episode == 7

        long_episode = parser.parse("[SubsPlease] One Piece - 1123 (1080p) [ABCDEF12].mkv")
        assert long_episode is not None
        assert long_episode.episode == 1123

        breaking_raw = runner.parse("Breaking.Bad.S01E05.1080p.BluRay.x264.DTS")
        assert breaking_raw is not None
        assert any(item["text"] == "Breaking Bad" for item in breaking_raw["title_variants"])
        assert breaking_raw["parser"]["fallback_used"] is True

        breaking = parser.parse("Breaking.Bad.S01E05.1080p.BluRay.x264.DTS")
        assert breaking is not None
        assert breaking.title_en == "Breaking Bad"

        one_piece_raw = runner.parse("[Skymoon-Raws][One Piece 海賊王][1158][ViuTV][WEB-RIP][CHT][SRT][1080p][MKV]")
        assert one_piece_raw is not None
        assert one_piece_raw["episode_ranges"] == [{"start": 1158, "end": 1158}]

        one_piece = parser.parse("[Skymoon-Raws][One Piece 海賊王][1158][ViuTV][WEB-RIP][CHT][SRT][1080p][MKV]")
        assert one_piece is not None
        assert one_piece.episode == 1158
    finally:
        runner.stop()
    # 进程内实现无子进程资源，stop 只负责释放模型引用
    assert runner.stop() is None
