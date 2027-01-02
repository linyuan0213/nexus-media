"""ONNX 标题模型运行器协议与进程内实现."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Protocol

try:
    from title_model_runner.infer import TitleParser
except ImportError:  # 推理依赖未安装时由上层回退到规则解析器
    TitleParser = None  # type: ignore[assignment]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_MODEL_DIR = _REPO_ROOT / "models" / "title-model"


class TitleModelRunner(Protocol):
    """标题模型运行器接口；实现可以是进程内 ONNX、HTTP sidecar 或测试替身."""

    @property
    def available(self) -> bool: ...

    def parse(self, title: str) -> dict[str, Any] | None: ...

    def parse_batch(self, titles: list[str]) -> list[dict[str, Any] | None]: ...

    def stop(self) -> None: ...


class OnnxTitleModelRunner:
    """在当前 Python 进程中懒加载并复用 ONNX 标题模型."""

    def __init__(self, model_dir: str | Path | None = None) -> None:
        self._model_dir = Path(model_dir) if model_dir else _DEFAULT_MODEL_DIR
        self._parser: Any = None
        self._lock = threading.RLock()

    @property
    def available(self) -> bool:
        model_exists = any((self._model_dir / name).exists() for name in ("model.int8.onnx", "model.onnx"))
        tokenizer_exists = (self._model_dir / "tokenizer.json").exists()
        return TitleParser is not None and model_exists and tokenizer_exists

    def _get_parser(self) -> Any:
        if TitleParser is None:
            raise RuntimeError("title model dependencies are unavailable")
        if self._parser is None:
            self._parser = TitleParser(self._model_dir, enable_fallbacks=True)
        return self._parser

    def parse(self, title: str) -> dict[str, Any] | None:
        if not self.available:
            return None
        with self._lock:
            try:
                return self._get_parser().parse(title)
            except Exception:  # noqa: BLE001
                return None

    def parse_batch(self, titles: list[str]) -> list[dict[str, Any] | None]:
        if not titles:
            return []
        if not self.available:
            return [None] * len(titles)
        results: list[dict[str, Any] | None] = []
        with self._lock:
            parser = self._get_parser()
            for title in titles:
                try:
                    results.append(parser.parse(title))
                except Exception:  # noqa: BLE001
                    results.append(None)
        return results

    def stop(self) -> None:
        with self._lock:
            self._parser = None
