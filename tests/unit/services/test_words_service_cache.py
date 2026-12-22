"""保存识别词后应立即刷新模块级识别词，不能等待 TTL."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from app.domain.word_processor import get_words_info, set_words_info
from app.services import words_service as words_service_module
from app.services.words_service import WordsService


class _Cache:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get(self, key: str) -> Any | None:
        return self.values.get(key)

    def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self.values[key] = value

    def clear(self) -> None:
        self.values.clear()


class _CacheManager:
    def __init__(self, cache: _Cache) -> None:
        self.cache = cache

    def get_or_create(self, *_args: Any, **_kwargs: Any) -> _Cache:
        return self.cache


def _row(replaced: str) -> SimpleNamespace:
    return SimpleNamespace(
        ID=1,
        REPLACED=replaced,
        REPLACE="",
        FRONT="",
        BACK="",
        OFFSET="",
        TYPE=2,
        GROUP_ID=-1,
        SEASON=0,
        ENABLED=1,
        REGEX=0,
        HELP="",
    )


class _WordRepo:
    def __init__(self) -> None:
        self.rows = [_row("旧词")]

    def get_custom_words(self, **_kwargs: Any) -> list[SimpleNamespace]:
        return list(self.rows)

    def insert_custom_word(self, replaced: str, **_kwargs: Any) -> bool:
        self.rows.append(_row(replaced))
        return True


def test_insert_custom_word_refreshes_module_words_immediately(monkeypatch):
    monkeypatch.setattr(words_service_module, "get_cache_manager", lambda: _CacheManager(_Cache()))
    repo = _WordRepo()
    svc = WordsService(cast(Any, MagicMock()), repo, cast(Any, MagicMock()))
    try:
        assert [word.REPLACED for word in get_words_info()] == ["旧词"]

        svc.insert_custom_word(
            replaced="新词",
            replace="",
            front="",
            back="",
            offset="",
            wtype=2,
            gid=-1,
            season=0,
            enabled=1,
            regex=0,
            whelp="",
            note="",
        )

        assert [word.REPLACED for word in get_words_info()] == ["旧词", "新词"]
    finally:
        set_words_info([])
