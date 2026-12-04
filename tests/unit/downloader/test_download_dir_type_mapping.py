"""下载目录类型：统一按媒体类型注册表映射."""

from app.domain.media_types import (
    MediaKind,
    MediaTypeDescriptor,
    ProviderMediaType,
    media_type_registry,
)
from app.downloader.client_factory import DownloadClientFactory
from app.media.models import MediaInfo


def _pick(media: MediaInfo, dirs: list[dict]) -> str | None:
    return DownloadClientFactory.get_download_dir_info(media, dirs)["path"]


def test_anime_matches_chinese_directory_type():
    media = MediaInfo(type=ProviderMediaType.ANIME, content_profile="anime")
    dirs = [
        {"type": "电视剧", "save_path": "/tv"},
        {"type": "动漫", "save_path": "/anime"},
        {"type": "电影", "save_path": "/movie"},
    ]
    assert _pick(media, dirs) == "/anime"


def test_standard_key_directory_type_matches():
    media = MediaInfo(type=ProviderMediaType.SERIES, content_profile="default")
    dirs = [{"type": "movie", "save_path": "/movie"}, {"type": "tv", "save_path": "/tv"}]
    assert _pick(media, dirs) == "/tv"


def test_type_mismatch_is_not_selected():
    media = MediaInfo(type=ProviderMediaType.SERIES, content_profile="default")
    assert _pick(media, [{"type": "动漫", "save_path": "/anime"}]) is None


def test_plugin_profile_prefers_profile_directory():
    media_type_registry.register(
        MediaTypeDescriptor(
            key="plugin:demo:adult",
            kind=MediaKind.MOVIE,
            display_name="AV",
            content_profiles=("adult",),
        )
    )
    try:
        media = MediaInfo(type=ProviderMediaType.MOVIE, content_profile="adult")
        dirs = [
            {"type": "电影", "save_path": "/movie"},
            {"type": "adult", "save_path": "/adult"},
        ]
        assert _pick(media, dirs) == "/adult"
    finally:
        media_type_registry.unregister_namespace("demo")


def test_profile_directory_can_be_identified_by_category():
    media_type_registry.register(
        MediaTypeDescriptor(
            key="plugin:demo:adult",
            kind=MediaKind.MOVIE,
            display_name="AV",
            content_profiles=("adult",),
        )
    )
    try:
        media = MediaInfo(type=ProviderMediaType.MOVIE, content_profile="adult")
        dirs = [
            {"type": "", "category": "adult", "save_path": "/adult"},
            {"type": "电影", "save_path": "/movie"},
        ]
        assert _pick(media, dirs) == "/adult"
    finally:
        media_type_registry.unregister_namespace("demo")
