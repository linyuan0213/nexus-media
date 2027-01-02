"""MediaRecognizerAdapter 外部标题识别适配器单元测试."""

from app.agent.agents.media_recognizer import MediaRecognizer, MediaResult
from app.agent.agents.recognizer_adapter import MediaRecognizerAdapter
from app.domain.media_types import ProviderMediaType


class _FakeRecognizer(MediaRecognizer):
    def __init__(self, ready: bool = True, result: MediaResult | None = None):
        self._ready = ready
        self._result = result

    @property
    def ready(self) -> bool:
        return self._ready

    def recognize(self, filename: str):
        return self._result

    def recognize_batch(self, filenames: list[str], batch_size: int = 0):
        return [self._result for _ in filenames]


class TestMediaRecognizerAdapter:
    def test_ready_delegates(self):
        assert MediaRecognizerAdapter(_FakeRecognizer(ready=True)).ready
        assert not MediaRecognizerAdapter(_FakeRecognizer(ready=False)).ready

    def test_parse_title_converts(self):
        result = MediaResult(title_cn="流浪地球", title_en="The Wandering Earth", year=2019, type="movie")
        recognizer = MediaRecognizerAdapter(_FakeRecognizer(result=result))
        parsed = recognizer.parse_title("流浪地球.2019.1080p")
        assert parsed is not None
        assert parsed.title_cn == "流浪地球"
        assert parsed.year == "2019"
        assert parsed.type == ProviderMediaType.MOVIE

    def test_parse_title_none_result(self):
        recognizer = MediaRecognizerAdapter(_FakeRecognizer(result=None))
        assert recognizer.parse_title("xxx") is None

    def test_parse_titles(self):
        result = MediaResult(title_cn="剧集", type="tv", season=2)
        recognizer = MediaRecognizerAdapter(_FakeRecognizer(result=result))
        results = recognizer.parse_titles(["a", "b"])
        assert len(results) == 2
        assert all(r is not None and r.type == ProviderMediaType.SERIES and r.season == 2 for r in results)

    def test_type_mapping(self):
        assert MediaRecognizerAdapter._map_type("anime") == ProviderMediaType.ANIME
        assert MediaRecognizerAdapter._map_type("unknown") is None
        assert MediaRecognizerAdapter._map_type(None) is None
