"""转移时用下载记录纠正媒体类型."""

from types import SimpleNamespace

from app.core.settings import settings
from app.domain.media_types import ProviderMediaType
from app.services.transfer.filetransfer_service import FileTransferService


def test_download_record_type_overrides_parser_type():
    media = SimpleNamespace(type=ProviderMediaType.SERIES, anchor_provider=None, content_profile=None, poster_path=None)
    record = SimpleNamespace(
        TYPE="movie",
        ANCHOR_PROVIDER="content_id",
        ANCHOR_EXTERNAL_ID="DEMO-969",
        IDENTITY_ID="identity-demo",
        CONTENT_PROFILE="demo",
        POSTER=None,
        TITLE="Demo title",
    )
    FileTransferService._apply_download_record_hint(media, record)
    assert media.type == ProviderMediaType.MOVIE


def test_anime_profile_overrides_legacy_tv_record_type():
    """历史动漫下载记录 TYPE=tv 时，按动画画像纠正为动漫，避免进电视剧库."""
    media = SimpleNamespace(type=ProviderMediaType.SERIES, anchor_provider=None, content_profile=None, poster_path=None)
    record = SimpleNamespace(
        TYPE="tv",
        ANCHOR_PROVIDER="bangumi",
        ANCHOR_EXTERNAL_ID="400602",
        IDENTITY_ID="identity-anime",
        CONTENT_PROFILE="anime",
        POSTER=None,
        TITLE="Demo anime",
    )
    FileTransferService._apply_download_record_hint(media, record)
    assert media.type == ProviderMediaType.ANIME


def test_transfer_policy_key_uses_anime_profile_mapping(monkeypatch):
    monkeypatch.setattr(settings.media, "metadata_default_policy", "tmdb_primary")
    monkeypatch.setattr(settings.media, "metadata_policy_by_profile", {"anime": "bangumi_primary"})
    media = SimpleNamespace(content_profile="anime", anchor_provider=None)

    assert FileTransferService._policy_key_for_media(None, media) == "bangumi_primary"
