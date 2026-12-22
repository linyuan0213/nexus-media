from types import SimpleNamespace
from unittest.mock import MagicMock

from app.domain.media_types import ProviderMediaType
from app.services.download_service import DownloadService


def _service(gateway: MagicMock | None = None):
    downloader = MagicMock()
    downloader.get_download_url.return_value = ""
    downloader.download.return_value = (None, True, "")
    searcher = MagicMock()
    service = DownloadService(
        downloader=downloader,
        searcher=searcher,
        sites=MagicMock(),
        site_engine=MagicMock(),
        indexer_service=MagicMock(),
        torrent_remover=MagicMock(),
        download_history_repo=MagicMock(),
        metadata_gateway=gateway or MagicMock(),
    )
    return service, downloader, searcher


def _search_result(**overrides):
    data = {
        "PAGEURL": "https://site/details/1",
        "ENCLOSURE": "https://site/download/1.torrent",
        "TITLE": "奥德赛",
        "TORRENT_NAME": "The.Odyssey.2026.1080p",
        "DESCRIPTION": "",
        "TYPE": "movie",
        "YEAR": "2026",
        "TMDBID": "1368337",
        "ANCHOR_PROVIDER": "tmdb",
        "ANCHOR_EXTERNAL_ID": "1368337",
        "IDENTITY_ID": "identity-movie",
        "CONTENT_PROFILE": "default",
        "POSTER": "",
        "SIZE": 1024,
        "SITE": "demo",
        "SEEDERS": 1,
        "PEERS": 0,
        "UPLOAD_VOLUME_FACTOR": 1.0,
        "DOWNLOAD_VOLUME_FACTOR": 1.0,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def test_search_download_keeps_row_identity_instead_of_reidentifying_by_title():
    gateway = MagicMock()
    gateway.resolve_by_title.side_effect = AssertionError("不应按标题重新识别已带身份的结果")
    service, downloader, searcher = _service(gateway)
    searcher.get_search_result_by_id.return_value = [_search_result()]

    result = service.download_from_search_results(1, "/downloads", "1", "tester", user_id=7)

    assert result.success is True
    gateway.resolve_by_title.assert_not_called()
    media = downloader.download.call_args.kwargs["media_info"]
    assert media.type == ProviderMediaType.MOVIE
    assert media.tmdb_id == "1368337"
    assert media.year == "2026"
    assert media.anchor_provider == "tmdb"
    assert media.anchor_external_id == "1368337"
    assert media.identity_id == "identity-movie"


def test_download_from_link_supports_explicit_identity_hints():
    gateway = MagicMock()
    gateway.resolve_by_title.side_effect = AssertionError("显式身份提示不应退回标题识别")
    service, downloader, _ = _service(gateway)

    result = service.download_from_link(
        site="demo",
        enclosure="https://site/download/1.torrent",
        title="奥德赛",
        description="",
        page_url="https://site/details/1",
        size="1024",
        seeders="1",
        peers="0",
        uploadvolumefactor="1",
        downloadvolumefactor="1",
        dl_dir="/downloads",
        dl_setting="1",
        user_name="tester",
        media_type="movie",
        year="2026",
        tmdb_id="1368337",
        anchor_provider="tmdb",
        anchor_external_id="1368337",
        identity_id="identity-movie",
    )

    assert result.success is True
    gateway.resolve_by_title.assert_not_called()
    media = downloader.download.call_args.kwargs["media_info"]
    assert media.type == ProviderMediaType.MOVIE
    assert media.tmdb_id == "1368337"
    assert media.year == "2026"
    assert media.anchor_provider == "tmdb"
    assert media.anchor_external_id == "1368337"
    assert media.identity_id == "identity-movie"
