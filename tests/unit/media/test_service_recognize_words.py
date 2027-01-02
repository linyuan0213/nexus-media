"""回归测试：自定义识别词（屏蔽 / 替换 / 集偏移）在转移识别路径生效"""

from unittest.mock import MagicMock

import pytest

from app.domain.media_utils import is_media_path
from app.domain.word_processor import process_title, set_words_info
from app.media.parser.unified import UnifiedParser
from app.media.service import MediaService

_IGNORE = {
    "TYPE": 1,
    "REGEX": 1,
    "ENABLED": 1,
    "REPLACED": r"\[EZTVx?\.to\]",
    "REPLACE": "",
    "FRONT": "",
    "BACK": "",
    "OFFSET": "",
}

_REPLACE = {
    "TYPE": 2,
    "REGEX": 1,
    "ENABLED": 1,
    "REPLACED": r"\[EZTVx?\.to\]",
    "REPLACE": "",
    "FRONT": "",
    "BACK": "",
    "OFFSET": "",
}

_TITLE = "The.Boys.S04E08.1080p.HEVC.x265-MeGusta[EZTVx.to].mkv"
_MULTILINGUAL_TITLE = (
    "【喵萌奶茶屋】★10月新番★[学生会也有洞 / Seitokai ni mo Ana wa Aru!][01-12][1080p][繁日双语][4.3GB]"
)


def _word(**overrides):
    fields = dict(_IGNORE)
    fields.update(overrides)
    return type("CustomWord", (object,), fields)()


def _identify_service() -> MediaService:
    svc = MediaService.__new__(MediaService)
    svc._parser = UnifiedParser()
    svc._llm_recognizer = MagicMock(ready=False)
    svc._llm_primary = False
    svc._lookup = MagicMock()
    svc._lookup.lookup.return_value = None
    svc._lookup.client.redis_cache.get_media.return_value = None
    svc._metadata_gateway = None
    svc._search_tmdbweb = False
    svc._search_keyword = None
    svc._episode_mapping_enabled = False
    return svc


@pytest.fixture
def no_words():
    set_words_info([])
    yield
    set_words_info([])


@pytest.fixture
def ignore_word():
    set_words_info([_word()])
    yield
    set_words_info([])


def test_transfer_path_applies_ignored_word(no_words, ignore_word):
    """转移路径（_apply_words + UnifiedParser）应套用屏蔽词，剥离站点标记."""
    rev, _sub = MediaService._apply_words(_TITLE)
    parsed = UnifiedParser().parse(rev)
    assert parsed is not None
    assert parsed.title_en == "The Boys"
    assert parsed.season == 4
    assert parsed.episode == 8


def test_without_words_builtin_marker_stripped(no_words):
    """无自定义识别词时，内置站点标记剥离仍生效，[EZTVx.to] 不抢占剧名."""
    rev, _sub = MediaService._apply_words(_TITLE)
    parsed = UnifiedParser().parse(rev)
    assert parsed is not None
    assert parsed.title_en == "The Boys"


def test_replace_word_applied(no_words):
    """替换词同样在转移路径生效."""
    set_words_info([_word(TYPE=2, REPLACED=r"\[EZTVx?\.to\]", REPLACE="")])
    rev, _sub = MediaService._apply_words(_TITLE)
    assert "EZT" not in rev
    parsed = UnifiedParser().parse(rev)
    assert parsed is not None
    assert parsed.title_en == "The Boys"


@pytest.mark.parametrize(
    ("offset", "expected"),
    [("EP+1", "The.Boys.S04E09.1080p.mkv"), ("EP-1", "The.Boys.S04E07.1080p.mkv")],
)
def test_offset_word_evaluates_ep_expression(no_words, offset, expected):
    word = _word(
        TYPE=4,
        REPLACED="",
        REPLACE="",
        FRONT="S04E",
        BACK="1080p",
        OFFSET=offset,
    )

    title, messages, used = process_title([word], "The.Boys.S04E08.1080p.mkv")

    assert title == expected
    assert messages == []
    assert used["offset"]


def test_fill_episode_from_parent_fills_when_missing():
    """文件名无集号时，从父目录名提取季/集（动漫单集目录携带 S01E07）."""
    parsed = UnifiedParser().parse("Sayonara.Lara.mkv")
    assert parsed is not None
    assert parsed.episode is None
    MediaService._fill_episode_from_parent_paths("/downloads/Sayonara.Lara.S01E07.2026.1080p/Sayonara.Lara.mkv", parsed)
    assert parsed.season == 1
    assert parsed.episode == 7


def test_fill_episode_from_parent_bare_index_overridden():
    """裸数字文件名（1.mkv）解析的索引不是集号，优先用父目录集号覆盖."""
    parsed = UnifiedParser().parse("1.mkv")
    assert parsed is not None
    MediaService._fill_episode_from_parent_paths("/downloads/Sparks.of.Tomorrow.S02E03.2026.1080p/1.mkv", parsed)
    assert parsed.season == 2
    assert parsed.episode == 3


def test_fill_episode_from_parent_does_not_override_existing():
    """文件名已解析出集号时不覆盖（避免集号冲突）."""
    parsed = UnifiedParser().parse("Sayonara.Lara.S01E07.2026.1080p.mkv")
    assert parsed is not None
    assert parsed.episode == 7
    MediaService._fill_episode_from_parent_paths(
        "/downloads/Sayonara.Lara.S01.2026.1080p/Sayonara.Lara.S01E07.2026.1080p.mkv", parsed
    )
    assert parsed.season == 1
    assert parsed.episode == 7


@pytest.mark.parametrize(
    "value",
    [
        "/downloads/Show.S01E01.mkv",
        "downloads/Show.S01E01.mkv",
        r"C:\downloads\Show.S01E01.mkv",
        r"\\server\share\Show.S01E01.mkv",
    ],
)
def test_media_path_detection_accepts_real_paths(value):
    assert is_media_path(value)


def test_identify_keeps_multilingual_slash_title(no_words):
    """片名中的 ` / ` 多语言分隔符不能被当作文件路径拆分."""
    assert not is_media_path(_MULTILINGUAL_TITLE)
    svc = _identify_service()

    info = svc.identify(_MULTILINGUAL_TITLE, strict=False, cache=False)

    assert info is not None
    assert info.cn_name == "学生会也有洞"
    assert info.en_name is not None
    assert info.en_name.casefold() == "seitokai ni mo ana wa aru!"
    assert info.begin_episode == 1
    assert info.end_episode == 12
    assert info.resource_team == "喵萌奶茶屋"
    assert info.resource_pix == "1080p"
    assert info.org_string == _MULTILINGUAL_TITLE


def test_fill_episode_from_parent_no_episode_anywhere():
    """文件名与父目录都无集号时不改动."""
    parsed = UnifiedParser().parse("Some.Movie.2024.1080p.mkv")
    assert parsed is not None
    MediaService._fill_episode_from_parent_paths("/downloads/Some.Movie.2024.1080p/Some.Movie.2024.1080p.mkv", parsed)
    assert parsed.episode is None
