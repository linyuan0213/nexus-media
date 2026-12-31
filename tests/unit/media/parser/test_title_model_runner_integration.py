"""进程内 ONNX 推理集成测试（无模型环境时跳过）."""

from __future__ import annotations

import pytest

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
    finally:
        runner.stop()
    # 进程内实现无子进程资源，stop 只负责释放模型引用
    assert runner.stop() is None
