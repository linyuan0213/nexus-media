"""转移：下载记录路径匹配、锚点季集补齐与记录消歧回归测试。"""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.domain.media_types import ProviderMediaType
from app.services.transfer.filetransfer_service import FileTransferService


def _service(records, tmp_path):
    parent = tmp_path / "anime"
    parent.mkdir()
    file_path = parent / "【10月】与暗黑召唤师秘密恋爱中 01【完全无修版】.mp4"
    file_path.write_bytes(b"x")

    svc = FileTransferService.__new__(FileTransferService)
    repo = MagicMock()
    repo.get_download_history_by_path.return_value = None
    repo.count_download_history_by_path.return_value = len(records)
    repo.get_download_history_list_by_path.return_value = records
    setattr(svc, "_history", SimpleNamespace(download_repo=repo))
    svc.media = MagicMock()
    svc.media.get_tmdb_info.return_value = {"id": 335790, "name": "黑暗召唤师在地下恋爱中"}
    return svc, str(file_path)


def test_disambiguates_by_filename_in_aggregated_dir(tmp_path):
    records = [
        SimpleNamespace(
            TMDBID=999,
            TYPE="anime",
            SE="S01 E09",
            TORRENT="[Group] 完全不相干的剧集 - 09",
            TITLE="不相干",
        ),
        SimpleNamespace(
            TMDBID=335790,
            TYPE="anime",
            SE="S01 E01",
            TORRENT="[完全无修版] 与暗黑召唤师秘密恋爱中 - 01 [简／繁] (1080p)",
            TITLE="黑暗召唤师在地下恋爱中",
        ),
    ]
    svc, file_path = _service(records, tmp_path)
    tmdb_info, media_type, _s, _e = svc._lookup_download_record(file_path)
    assert tmdb_info is not None
    assert media_type == ProviderMediaType.ANIME


def test_ambiguous_records_return_none(tmp_path):
    records = [
        SimpleNamespace(TMDBID=1, TYPE="anime", SE="S01 E01", TORRENT="[A] 甲剧 - 01", TITLE="甲剧"),
        SimpleNamespace(TMDBID=2, TYPE="anime", SE="S01 E01", TORRENT="[B] 乙剧 - 01", TITLE="乙剧"),
    ]
    svc, file_path = _service(records, tmp_path)
    tmdb_info, media_type, _s, _e = svc._lookup_download_record(file_path)
    assert tmdb_info is None and media_type is None


def test_same_tmdb_multiple_records_not_ambiguous(tmp_path):
    """同一部剧的多条记录（同名同 TMDB）分列前二，不应判为歧义。"""
    records = [
        SimpleNamespace(
            TMDBID=335790,
            TYPE="anime",
            SE="S01 E01",
            TORRENT="[完全无修版] 与暗黑召唤师秘密恋爱中 - 01 [简／繁] (1080p)",
            TITLE="黑暗召唤师在地下恋爱中",
        ),
        SimpleNamespace(
            TMDBID=335790,
            TYPE="anime",
            SE="S01 E02",
            TORRENT="[完全无修版] 与暗黑召唤师秘密恋爱中 - 02 [简／繁] (1080p)",
            TITLE="黑暗召唤师在地下恋爱中",
        ),
        SimpleNamespace(TMDBID=295071, TYPE="anime", SE="S01 E11", TORRENT="[ANi] 再见菈菈 - 11", TITLE="再见菈菈"),
    ]
    svc, file_path = _service(records, tmp_path)
    tmdb_info, media_type, _s, _e = svc._lookup_download_record(file_path)
    assert tmdb_info is not None
    assert media_type == ProviderMediaType.ANIME


def test_apply_download_record_hint_keeps_anchor_without_tmdb():
    media = SimpleNamespace(
        anchor_provider=None,
        anchor_external_id=None,
        identity_id=None,
        content_profile="default",
        poster_path=None,
        title="",
    )
    record = SimpleNamespace(
        ANCHOR_PROVIDER="content_id",
        ANCHOR_EXTERNAL_ID="CUSTOM-0001",
        IDENTITY_ID="I1",
        CONTENT_PROFILE="custom",
        POSTER="http://poster",
        TITLE="Custom Title",
    )

    FileTransferService._apply_download_record_hint(media, record)

    assert media.anchor_provider == "content_id"
    assert media.anchor_external_id == "CUSTOM-0001"
    assert media.identity_id == "I1"
    assert media.content_profile == "custom"
    assert media.poster_path == "http://poster"
    assert media.title == "Custom Title"


def test_find_download_record_matches_ancestor_save_path(tmp_path):
    download_root = tmp_path / "downloads" / "电影"
    torrent_dir = download_root / "The.Odyssey.2026"
    torrent_dir.mkdir(parents=True)
    media_file = torrent_dir / "The.Odyssey.2026.mkv"
    media_file.write_bytes(b"x")
    record = SimpleNamespace(
        TMDBID="1368337",
        TYPE="movie",
        ANCHOR_PROVIDER="tmdb",
        ANCHOR_EXTERNAL_ID="1368337",
        TITLE="奥德赛",
        TORRENT="The.Odyssey.2026",
    )
    repo = MagicMock()
    repo.get_download_history_by_path.side_effect = lambda path: (
        record if os.path.normpath(path) == os.path.normpath(str(download_root)) else None
    )
    repo.count_download_history_by_path.side_effect = lambda path: (
        1 if os.path.normpath(path) == os.path.normpath(str(download_root)) else 0
    )
    svc = FileTransferService.__new__(FileTransferService)
    setattr(svc, "_history", SimpleNamespace(download_repo=repo))

    assert svc._find_download_record(str(torrent_dir)) is record
    assert svc._find_download_record(str(media_file)) is record


def test_anchor_fast_path_parses_filename_season_episode(monkeypatch):
    svc = FileTransferService.__new__(FileTransferService)
    svc._metadata_gateway = None
    resolver = MagicMock()
    resolver.resolve.return_value = SimpleNamespace(series_key="series-key", title="")
    monkeypatch.setattr(
        "app.services.transfer.filetransfer_service.SeriesService",
        MagicMock(return_value=resolver),
    )
    record = SimpleNamespace(
        TYPE="anime",
        CONTENT_PROFILE="anime",
        TITLE="Kusuriya no Hitorigoto 2nd Season",
        YEAR="2023",
        ANCHOR_PROVIDER="bangumi",
        ANCHOR_EXTERNAL_ID="486347",
        IDENTITY_ID="identity-bgm",
        TOTAL=24,
    )
    path = "/downloads/[字幕组&压制组] Kusuriya no Hitorigoto 2nd Season [25][Ma10p_1080p][x265_flac].mkv"

    info = svc._media_info_from_anchor_record(record, path, 2, None)

    assert info is not None
    assert info.title == "Kusuriya no Hitorigoto 2nd Season"
    assert info.year == "2023"
    assert info.begin_season == 2
    assert info.begin_episode == 25
    assert info.end_episode == 25
    assert info.anchor_provider == "bangumi"
    assert info.anchor_external_id == "486347"
    assert info.identity_id == "identity-bgm"


def test_anchor_fast_path_prefers_filename_episode_over_download_record(monkeypatch):
    """多集下载记录只保存起始集号时，E10 文件名不能被记录中的 E09 覆盖."""
    svc = FileTransferService.__new__(FileTransferService)
    svc._metadata_gateway = None
    resolver = MagicMock()
    resolver.resolve.return_value = SimpleNamespace(series_key="series-key", title="美顺与长生")
    monkeypatch.setattr(
        "app.services.transfer.filetransfer_service.SeriesService",
        MagicMock(return_value=resolver),
    )
    record = SimpleNamespace(
        TYPE="tv",
        CONTENT_PROFILE="default",
        TITLE="美顺与长生",
        YEAR="2026",
        ANCHOR_PROVIDER="douban",
        ANCHOR_EXTERNAL_ID="36640248",
        IDENTITY_ID="identity-douban",
        TOTAL=None,
    )
    path = (
        "/down/影视/Download/电视剧/美顺与长生.Mei.Shun.Yu.Chang.Sheng.S01.2026.1080p.MGTV.WEB-DL.H.264.AAC.2.0-LongWeb/"
        "美顺与长生.Mei.Shun.Yu.Chang.Sheng.S01E10.2026.1080p.MGTV.WEB-DL.H.264.AAC.2.0-LongWeb.mkv"
    )

    info = svc._media_info_from_anchor_record(record, path, 1, 9)

    assert info is not None
    assert info.begin_season == 1
    assert info.begin_episode == 10
    assert info.end_episode == 10


def test_anchor_fast_path_uses_record_episode_when_filename_has_none(monkeypatch):
    """文件名没有集号时，仍使用下载记录中的季集兜底."""
    svc = FileTransferService.__new__(FileTransferService)
    svc._metadata_gateway = None
    resolver = MagicMock()
    resolver.resolve.return_value = SimpleNamespace(series_key="series-key", title="美顺与长生")
    monkeypatch.setattr(
        "app.services.transfer.filetransfer_service.SeriesService",
        MagicMock(return_value=resolver),
    )
    record = SimpleNamespace(
        TYPE="tv",
        CONTENT_PROFILE="default",
        TITLE="美顺与长生",
        YEAR="2026",
        ANCHOR_PROVIDER="douban",
        ANCHOR_EXTERNAL_ID="36640248",
        IDENTITY_ID="identity-douban",
        TOTAL=None,
    )
    path = "/down/影视/link/tv/国产剧/美顺与长生 (2026)/Season 1/美顺与长生.mkv"

    info = svc._media_info_from_anchor_record(record, path, 1, 9)

    assert info is not None
    assert info.begin_season == 1
    assert info.begin_episode == 9
    assert info.end_episode == 9
