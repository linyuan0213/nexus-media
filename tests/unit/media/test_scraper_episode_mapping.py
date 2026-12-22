"""TMDB/Bangumi 分集匹配与 NFO 输出回归测试。"""

import os
from types import SimpleNamespace
from typing import Any, cast

from app.domain.media_types import ProviderMediaType
from app.media.metadata import EpisodeRecord, FieldValue, MediaMetadata, ProviderRef
from app.media.scraper import Scraper
from app.media.scraper.nfo_generator import NfoGenerator, select_episode


class _NfoSaver:
    def __init__(self):
        self.saved: dict[str, str] = {}

    def save_nfo(self, doc, path):
        self.saved[path] = doc.toxml()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(doc.toxml())

    def download(self, *_args, **_kwargs):
        return False


def test_select_episode_falls_back_to_season_order():
    episodes = [
        {"episode_number": 1156, "name": "first"},
        {"episode_number": 1157, "name": "second"},
    ]
    first = select_episode(episodes, 1)
    second = select_episode(episodes, 2)
    assert first is not None and first["name"] == "first"
    assert second is not None and second["name"] == "second"


def test_select_episode_keeps_exact_match():
    episodes = [{"episode_number": 1, "name": "first"}, {"episode_number": 2, "name": "second"}]
    match = select_episode(episodes, 1)
    assert match is not None and match["name"] == "first"


def test_bangumi_snapshot_without_seasons_still_writes_season_and_episode_nfo(tmp_path):
    downloader = _NfoSaver()
    scraper = cast(Any, Scraper.__new__(Scraper))
    scraper._scraper_nfo = {
        "tv": {"basic": True, "season_basic": True, "episode_basic": True},
    }
    scraper._scraper_pic = {}
    scraper._local = SimpleNamespace(dst_backend=None)
    scraper._metadata_gateway = None
    scraper.fanart = None
    scraper._downloader = downloader
    scraper._nfo_gen = NfoGenerator(downloader)
    snapshot = MediaMetadata(
        identity_id="identity-bgm",
        media_type=ProviderMediaType.ANIME,
        content_profile="anime",
        primary_provider="bangumi",
        refs=[ProviderRef(provider="bangumi", external_id="486347", media_type=ProviderMediaType.ANIME)],
        fields={
            "title": FieldValue(value="药屋少女的呢喃 第二季", provider="bangumi", external_id="486347"),
            "year": FieldValue(value="2024", provider="bangumi", external_id="486347"),
        },
        episodes=[
            EpisodeRecord(
                season_number=1,
                episode_number=25,
                title="第25集",
                air_date="2024-01-01",
                overview="Bangumi 分集简介",
            )
        ],
    )
    media = SimpleNamespace(
        type=ProviderMediaType.ANIME,
        content_profile="anime",
        title="药屋少女的呢喃 第二季",
        get_season_seq=lambda: "2",
        get_episode_seq=lambda: "25",
    )
    season_dir = tmp_path / "药屋少女的呢喃 (2023)" / "Season 2"
    season_dir.mkdir(parents=True)

    scraper._scrape_tv_from_snapshot(
        snapshot,
        media,
        str(season_dir),
        "S02E25",
        ".mkv",
        force_nfo=True,
        force_pic=False,
    )

    assert os.path.exists(season_dir.parent / "tvshow.nfo")
    assert os.path.exists(season_dir / "season.nfo")
    assert os.path.exists(season_dir / "S02E25.nfo")
    episode_xml = (season_dir / "S02E25.nfo").read_text(encoding="utf-8")
    season_xml = (season_dir / "season.nfo").read_text(encoding="utf-8")
    assert "<title>第25集</title>" in episode_xml
    assert "<season>2</season>" in episode_xml
    assert "<episode>25</episode>" in episode_xml
    assert "<seasonnumber>2</seasonnumber>" in season_xml
