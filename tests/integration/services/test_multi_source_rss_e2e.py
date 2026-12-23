"""多源 RSS 端到端集成测试（真实 SQLite 仓储与订阅服务）."""

from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from app.db.engine import get_engine
from app.db.models import Base
from app.db.repositories.media_identity_repository import MediaIdentityRepository
from app.db.repositories.subscribe_repository import SubscribeRepository
from app.domain.entities.rss import SubscribeState
from app.domain.media_types import ProviderMediaType
from app.media.models import MediaInfo
from app.media.service import MediaService
from app.services.identity_resolver import IdentityResolver
from app.services.rss_processor import RssHelper
from app.services.subscribe.management.service import SubscribeService
from app.services.subscribe.matcher import SubscribeMatcher
from app.services.subscribe.strategies.rss_feed import RssFeedStrategy
from app.services.subscribe_repo_adapter import (
    SubscribeHistoryRepositoryAdapter,
    SubscribeMovieRepositoryAdapter,
    SubscribeTvEpisodeRepositoryAdapter,
    SubscribeTvRepositoryAdapter,
)


@pytest.fixture(autouse=True)
def _isolated_database():
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


def test_bangumi_subscription_rss_poll_reaches_download_without_tmdb():
    identity_id = (
        IdentityResolver()
        .resolve_values(
            provider="bangumi",
            external_id="486347",
            title="药屋少女的呢喃",
            year="2023",
            media_type="anime",
            content_profile="anime",
        )
        .identity_id
    )
    assert identity_id
    identity_repo = MediaIdentityRepository()
    identity_repo.update_aliases(identity_id, ["药屋少女的呢喃", "The Apothecary Diaries"])
    assert [(ref.PROVIDER, ref.EXTERNAL_ID) for ref in identity_repo.list_refs(identity_id)] == [("bangumi", "486347")]

    tv_repo = SubscribeTvRepositoryAdapter()
    tv_episode_repo = SubscribeTvEpisodeRepositoryAdapter()
    subscription_media = MediaInfo(type=ProviderMediaType.ANIME, title="药屋少女的呢喃", year="2023")
    subscription_media.begin_season = 1
    rssid = tv_repo.insert(
        media_info=subscription_media,
        total=12,
        lack=1,
        state=SubscribeState.RUNNING.value,
        rss_sites=["site1"],
        total_ep=12,
        current_ep=12,
        identity_id=identity_id,
        anchor_provider="bangumi",
        anchor_external_id="486347",
        content_profile="anime",
        provider="bangumi",
        metadata_ref=f"id:{identity_id}",
        keyword="药屋少女的呢喃",
    )
    assert rssid > 0
    tv_episode_repo.update(rssid, [12])

    lookup_mock = MagicMock()
    media_service = MediaService(tmdb_lookup=lookup_mock, llm_parser=MagicMock(ready=False))
    sites = MagicMock()
    sites.get_site_names.return_value = ["site1"]
    sites.get_sites.return_value = [{"id": 1, "name": "site1", "rssurl": "http://rss", "pri": "1"}]
    sites.check_ratelimit.return_value = False
    indexer_service = MagicMock()
    indexer_service.get_user_indexer_names.return_value = []
    downloader = MagicMock()
    downloader.check_exists_medias.return_value = (False, {}, None)
    downloader.get_torrent_episodes.return_value = ([12], "/tmp/a.torrent")
    captured_downloads: list[MediaInfo] = []

    def _batch_download(_in_from, media_list, _need_tvs=None, **_kwargs):
        captured_downloads.extend(media_list)
        return list(media_list), {}

    downloader.batch_download.side_effect = _batch_download
    download_repo = MagicMock()
    download_repo.is_completed_by_identity.return_value = False
    subscribe = SubscribeService(
        movie_repo=SubscribeMovieRepositoryAdapter(),
        tv_repo=tv_repo,
        tv_episode_repo=tv_episode_repo,
        history_repo=SubscribeHistoryRepositoryAdapter(),
        message=MagicMock(),
        media_service=media_service,
        downloader=downloader,
        sites=sites,
        indexer_service=indexer_service,
        filter_service=MagicMock(),
        event_bus=MagicMock(),
        system_config=MagicMock(),
        download_repo=download_repo,
        user_repo=MagicMock(),
        metadata_gateway=None,
    )
    subscriptions = subscribe.get_subscribe_tvs(state=SubscribeState.RUNNING.value)
    subscription = subscriptions[str(rssid)]
    assert subscription["identity_id"] == identity_id
    assert subscription["anchor_provider"] == "bangumi"
    assert "The Apothecary Diaries" in subscription["aliases"]

    article = {
        "title": "The Apothecary Diaries S01E12 2026 1080p WEB-DL",
        "description": "药屋少女的呢喃 第12集",
        "enclosure": "http://site/a.torrent",
        "link": "http://site/page",
        "size": 2 * 1024**3,
    }
    rsshelper = RssHelper(site_engine=MagicMock())
    cast(Any, rsshelper).parse_rssxml = MagicMock(return_value=[article])
    strategy = RssFeedStrategy(
        media=media_service,
        downloader=downloader,
        sites=sites,
        siteconf=MagicMock(),
        download_repo=download_repo,
        rss_repo=SubscribeHistoryRepositoryAdapter(),
        rsshelper=rsshelper,
        subscribe=subscribe,
        matcher=SubscribeMatcher(),
        message=MagicMock(),
        coordinator=None,
        system_config=MagicMock(),
    )

    strategy._do_rss_poll()

    lookup_mock.lookup.assert_not_called()
    lookup_mock.get_tmdb_info.assert_not_called()
    assert len(captured_downloads) == 1
    candidate = captured_downloads[0]
    assert candidate.identity_id == identity_id
    assert candidate.anchor_provider == "bangumi"
    assert candidate.anchor_external_id == "486347"
    assert candidate.rssid == rssid
    assert candidate.title == "药屋少女的呢喃"

    torrent_row = SubscribeRepository().get_rss_torrent_by_enclosure(article["enclosure"])
    assert torrent_row is not None
    assert torrent_row.IDENTITY_ID == identity_id
    assert torrent_row.ANCHOR_PROVIDER == "bangumi"
    assert torrent_row.ANCHOR_EXTERNAL_ID == "486347"
    assert torrent_row.CONTENT_PROFILE == "anime"
