"""刮削模块单元测试."""

import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.core.settings import settings
from app.domain.media_types import ProviderMediaType
from app.media.models import MediaInfo
from app.media.scraper import Scraper
from app.media.scraper.chinese_credits import ChineseCredits
from app.media.scraper.image_downloader import ImageDownloader
from app.media.scraper.media_library import MediaLibrary


class TestImageDownloaderExtension:
    def test_guess_extension_from_url_path(self):
        assert ImageDownloader._guess_extension("https://example.com/poster.jpg") == ".jpg"
        assert ImageDownloader._guess_extension("https://example.com/backdrop.png?w=500") == ".png"

    def test_guess_extension_no_dot_fallback(self):
        assert ImageDownloader._guess_extension("https://image.tmdb.org/t/p/original/abc123") == ".jpg"

    def test_guess_extension_query_only_no_path(self):
        assert ImageDownloader._guess_extension("https://example.com/?image=abc") == ".jpg"

    def test_resolve_extension_from_content_type(self):
        result = ImageDownloader._resolve_extension("/out/poster.xyz", "image/png")
        assert result == "/out/poster.png"

    def test_resolve_extension_unknown_content_type(self):
        result = ImageDownloader._resolve_extension("/out/fanart.jpg", "application/octet-stream")
        assert result == "/out/fanart.jpg"

    def test_resolve_extension_content_type_with_charset(self):
        result = ImageDownloader._resolve_extension("/out/backdrop.webp", "image/jpeg; charset=utf-8")
        assert result == "/out/backdrop.jpg"

    def test_resolve_extension_all_types(self):
        for ct, ext in [
            ("image/jpeg", ".jpg"),
            ("image/png", ".png"),
            ("image/webp", ".webp"),
            ("image/gif", ".gif"),
            ("image/bmp", ".bmp"),
            ("image/tiff", ".tiff"),
            ("image/svg+xml", ".svg"),
        ]:
            result = ImageDownloader._resolve_extension("/out/img.bin", ct)
            assert result == f"/out/img{ext}"

    def test_download_saves_with_correct_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            downloader = ImageDownloader(tmp)
            with patch("app.media.scraper.image_downloader.HttpClient") as mock_http:
                mock_response = MagicMock()
                mock_response.content = b"fake-jpeg"
                mock_response.headers = {"content-type": "image/jpeg"}
                mock_http.return_value.get.return_value = mock_response

                downloader.download("https://example.com/t/p/original/abc123", tmp, "poster")

                mock_http.return_value.get.assert_called_once_with(
                    url="https://example.com/t/p/original/abc123", raise_exception=True
                )
                poster_path = os.path.join(tmp, "poster.jpg")
                assert os.path.exists(poster_path)
                with open(poster_path, "rb") as f:
                    assert f.read() == b"fake-jpeg"


class TestChineseCredits:
    def test_match_no_douban_info(self):
        svc = MagicMock()
        gateway = MagicMock()
        gateway.person_aka_names = svc.get_tmdbperson_aka_names
        credits = ChineseCredits(gateway)
        directors, actors = credits.match([{"name": "John"}], [{"name": "Jane"}], None)
        assert directors == [{"name": "John"}]
        assert actors == [{"name": "Jane"}]

    def test_match_empty_douban_info(self):
        svc = MagicMock()
        gateway = MagicMock()
        gateway.person_aka_names = svc.get_tmdbperson_aka_names
        credits = ChineseCredits(gateway)
        directors, actors = credits.match([{"name": "John"}], [{"name": "Jane"}], {})
        assert directors == [{"name": "John"}]
        assert actors == [{"name": "Jane"}]

    def test_match_director_by_latin_name(self):
        svc = MagicMock()
        svc.get_tmdbperson_aka_names.return_value = ["Christopher Nolan"]
        gateway = MagicMock()
        gateway.person_aka_names = svc.get_tmdbperson_aka_names
        credits = ChineseCredits(gateway)

        douban = {
            "directors": [{"name": "克里斯托弗·诺兰", "latin_name": "Christopher Nolan"}],
            "actors": [],
        }
        directors, _ = credits.match([{"name": "Christopher Nolan", "id": 1}], [], douban)
        assert directors[0]["name"] == "克里斯托弗·诺兰"

    def test_match_actor_by_aka_name(self):
        svc = MagicMock()
        svc.get_tmdbperson_aka_names.return_value = ["Leonardo DiCaprio", "Leo"]
        gateway = MagicMock()
        gateway.person_aka_names = svc.get_tmdbperson_aka_names
        credits = ChineseCredits(gateway)

        douban = {
            "directors": [],
            "actors": [{"name": "莱昂纳多·迪卡普里奥", "latin_name": "Leonardo DiCaprio", "character": "饰 杰克"}],
        }
        _, actors = credits.match([], [{"name": "Leonardo DiCaprio", "id": 2}], douban)
        assert actors[0]["name"] == "莱昂纳多·迪卡普里奥"

    def test_match_no_latin_name_fallback_to_name(self):
        svc = MagicMock()
        svc.get_tmdbperson_aka_names.return_value = []
        gateway = MagicMock()
        gateway.person_aka_names = svc.get_tmdbperson_aka_names
        credits = ChineseCredits(gateway)

        douban = {"directors": [{"name": "王家卫", "latin_name": ""}], "actors": []}
        directors, _ = credits.match([{"name": "王家卫", "id": 3}], [], douban)
        assert directors[0]["name"] == "王家卫"

    def test_match_character_cleaning(self):
        svc = MagicMock()
        svc.get_tmdbperson_aka_names.return_value = ["Tom Hanks"]
        gateway = MagicMock()
        gateway.person_aka_names = svc.get_tmdbperson_aka_names
        credits = ChineseCredits(gateway)

        douban = {
            "directors": [],
            "actors": [{"name": "汤姆·汉克斯", "latin_name": "Tom Hanks", "character": "饰 Forrest Gump"}],
        }
        _, actors = credits.match([], [{"name": "Tom Hanks", "id": 4}], douban)
        assert actors[0]["name"] == "汤姆·汉克斯"
        assert actors[0]["character"] == "Forrest Gump"


class TestNfoGenerator:
    def test_gen_season_nfo(self):
        from app.media.scraper.nfo_generator import NfoGenerator

        mock_dl = MagicMock()
        gen = NfoGenerator(mock_dl)

        seasoninfo = {"overview": "A great season", "air_date": "2024-01-01"}
        with tempfile.TemporaryDirectory() as tmp:
            gen.gen_season_nfo(seasoninfo, 1, tmp)

            mock_dl.save_nfo.assert_called_once()
            doc, out_path = mock_dl.save_nfo.call_args[0]
            assert os.path.basename(out_path) == "season.nfo"
            assert os.path.dirname(out_path) == tmp

    def test_gen_episode_nfo(self):
        from app.media.scraper.nfo_generator import NfoGenerator

        mock_dl = MagicMock()
        gen = NfoGenerator(mock_dl)

        episode = {
            "episode_number": 3,
            "name": "Test Episode",
            "overview": "Test overview",
            "air_date": "2024-01-15",
            "vote_average": 8.5,
            "id": 1001,
            "crew": [],
            "guest_stars": [],
        }
        seasoninfo = {"episodes": [episode]}
        scraper_nfo = {"episode_basic": True, "episode_credits": True}
        with tempfile.TemporaryDirectory() as tmp:
            gen.gen_episode_nfo(seasoninfo, scraper_nfo, 1, 3, tmp, "S01E03")

            mock_dl.save_nfo.assert_called_once()
            doc, out_path = mock_dl.save_nfo.call_args[0]
            assert os.path.basename(out_path) == "S01E03.nfo"

    def test_gen_episode_nfo_not_found(self):
        from app.media.scraper.nfo_generator import NfoGenerator

        mock_dl = MagicMock()
        gen = NfoGenerator(mock_dl)

        seasoninfo = {"episodes": [{"episode_number": 1, "name": "Pilot"}]}
        scraper_nfo = {"episode_basic": True}
        with tempfile.TemporaryDirectory() as tmp:
            gen.gen_episode_nfo(seasoninfo, scraper_nfo, 1, 99, tmp, "S01E99")
            mock_dl.save_nfo.assert_not_called()


class TestMediaLibrary:
    def test_get_tmdbid_from_nfo_found(self):
        from app.media.scraper.media_library import MediaLibrary

        nfo_content = """<?xml version="1.0" encoding="utf-8"?>
        <movie>
            <uniqueid type="tmdb" default="true">12345</uniqueid>
        </movie>"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".nfo", delete=False) as f:
            f.write(nfo_content)
            nfo_path = f.name

        try:
            result = MediaLibrary.get_tmdbid_from_nfo(nfo_path)
            assert result == "12345"
        finally:
            os.unlink(nfo_path)

    def test_get_tmdbid_from_nfo_uppercase_type(self):
        from app.media.scraper.media_library import MediaLibrary

        nfo_content = """<?xml version="1.0" encoding="utf-8"?>
        <tvshow>
            <uniqueid type="TMDB">67890</uniqueid>
        </tvshow>"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".nfo", delete=False) as f:
            f.write(nfo_content)
            nfo_path = f.name

        try:
            result = MediaLibrary.get_tmdbid_from_nfo(nfo_path)
            assert result == "67890"
        finally:
            os.unlink(nfo_path)

    def test_get_tmdbid_from_nfo_not_found(self):
        from app.media.scraper.media_library import MediaLibrary

        nfo_content = """<?xml version="1.0" encoding="utf-8"?>
        <movie>
            <title>No ID Here</title>
        </movie>"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".nfo", delete=False) as f:
            f.write(nfo_content)
            nfo_path = f.name

        try:
            result = MediaLibrary.get_tmdbid_from_nfo(nfo_path)
            assert result is None
        finally:
            os.unlink(nfo_path)

    def test_get_library_files_filters_non_media_single_file(self, tmp_path):
        media_file = tmp_path / "episode.mkv"
        subtitle_file = tmp_path / "episode.ass"
        media_file.write_bytes(b"video")
        subtitle_file.write_text("subtitle", encoding="utf-8")

        assert list(MediaLibrary.get_library_files(str(media_file))) == [str(media_file)]
        assert list(MediaLibrary.get_library_files(str(subtitle_file))) == []
        assert list(MediaLibrary.get_library_files(str(tmp_path))) == [str(media_file)]

    def test_get_library_files_remote_filters_single_non_media_file(self):
        backend = MagicMock()
        backend.stat.return_value = SimpleNamespace(size=0, mtime=0.0, is_dir=False)
        backend.exists.return_value = True

        assert list(MediaLibrary.get_library_files("/remote/episode.mkv", backend=backend)) == ["/remote/episode.mkv"]
        assert list(MediaLibrary.get_library_files("/remote/episode.ass", backend=backend)) == []

    def test_get_library_files_remote_filters_directory_contents(self):
        backend = MagicMock()
        backend.stat.return_value = SimpleNamespace(is_dir=True)
        backend.list_dir.return_value = [
            SimpleNamespace(path="/remote/episode.mkv", is_dir=False),
            SimpleNamespace(path="/remote/episode.ass", is_dir=False),
        ]

        assert list(MediaLibrary.get_library_files("/remote", backend=backend)) == ["/remote/episode.mkv"]

    def test_get_tmdbid_from_nfo_tmdbid_element(self):
        from app.media.scraper.media_library import MediaLibrary

        nfo_content = """<?xml version="1.0" encoding="utf-8"?>
        <movie>
            <tmdbid>11111</tmdbid>
        </movie>"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".nfo", delete=False) as f:
            f.write(nfo_content)
            nfo_path = f.name

        try:
            result = MediaLibrary.get_tmdbid_from_nfo(nfo_path)
            assert result == "11111"
        finally:
            os.unlink(nfo_path)


def test_compose_standard_snapshot_uses_transfer_ledger_bangumi_anchor():
    ledger_row = SimpleNamespace(
        ANCHOR_PROVIDER="bangumi",
        ANCHOR_EXTERNAL_ID="486347",
        CONTENT_PROFILE="anime",
        IDENTITY_ID="identity-bgm",
        MEDIA_TYPE="anime",
        TMDBID=0,
        TITLE="药屋少女的呢喃 第二季",
        YEAR="2024",
    )
    repo = MagicMock()
    repo.get_transfer_info_by_dest_path.return_value = [ledger_row]
    gateway = MagicMock()
    gateway.compose_for_media.return_value = object()
    scraper = Scraper.__new__(Scraper)
    scraper._metadata_gateway = gateway
    scraper._download_history_tmdb = MagicMock(return_value=(None, "", None, None, None))
    media_info = MediaInfo(
        type=ProviderMediaType.SERIES,
        title="药屋少女的呢喃 第二季",
        begin_season=2,
        begin_episode=25,
    )
    file_path = "/media/动漫/药屋少女的呢喃 (2023)/Season 2/S02E25.mkv"

    with patch("app.media.scraper.TransferRepository", return_value=repo):
        snapshot = scraper._compose_standard_snapshot(file_path, media_info)

    assert snapshot is not None
    assert media_info.anchor_provider == "bangumi"
    assert media_info.anchor_external_id == "486347"
    assert media_info.identity_id == "identity-bgm"
    assert media_info.type == ProviderMediaType.ANIME
    assert media_info.content_profile == "anime"
    kwargs = gateway.compose_for_media.call_args.kwargs
    assert kwargs["anchor_provider"] == "bangumi"
    assert kwargs["content_profile"] == "anime"
    assert kwargs["with_episodes"] is True


def test_compose_standard_snapshot_uses_identity_refs_when_ledger_has_no_anchor():
    ledger_row = SimpleNamespace(
        ANCHOR_PROVIDER=None,
        ANCHOR_EXTERNAL_ID=None,
        CONTENT_PROFILE="anime",
        IDENTITY_ID="identity-bgm",
        MEDIA_TYPE="anime",
        TMDBID=0,
        TITLE="药屋少女的呢喃 第二季",
        YEAR="2024",
    )
    repo = MagicMock()
    repo.get_transfer_info_by_dest_path.return_value = [ledger_row]
    gateway = MagicMock()
    gateway.identity_detail.return_value = {
        "refs": [
            {"PROVIDER": "bangumi", "EXTERNAL_ID": "486347"},
            {"PROVIDER": "tmdb", "EXTERNAL_ID": "24680"},
        ]
    }
    gateway.compose_for_media.return_value = object()
    scraper = Scraper.__new__(Scraper)
    scraper._metadata_gateway = gateway
    scraper._download_history_tmdb = MagicMock(return_value=(None, "", None, None, None))
    media_info = MediaInfo(type=ProviderMediaType.SERIES, title="药屋少女的呢喃 第二季")

    with patch("app.media.scraper.TransferRepository", return_value=repo):
        snapshot = scraper._compose_standard_snapshot(
            "/media/动漫/药屋少女的呢喃 (2023)/Season 2/S02E25.mkv", media_info
        )

    assert snapshot is not None
    assert media_info.anchor_provider == "bangumi"
    assert media_info.anchor_external_id == "486347"
    assert media_info.identity_id == "identity-bgm"
    assert media_info.content_profile == "anime"
    gateway.identity_detail.assert_called_once_with("identity-bgm", allow_private=True)


def test_profile_media_info_keeps_filename_season_episode(monkeypatch):
    parsed = SimpleNamespace(
        content_profile="anime",
        anchor_external_id="486347",
        anchor_provider="bangumi",
        type=ProviderMediaType.ANIME,
    )
    parser = MagicMock()
    parser.extract.return_value = parsed
    monkeypatch.setattr("app.media.scraper.ParserChain", lambda: parser)

    media_info = Scraper._profile_media_info("/media/动漫/药屋少女的呢喃 (2023)/Season 2/S02E25.mkv")

    assert media_info is not None
    assert media_info.begin_season == 2
    assert media_info.begin_episode == 25
    assert media_info.anchor_provider == "bangumi"
    assert media_info.anchor_external_id == "486347"


def test_compose_standard_snapshot_uses_profile_policy_search_fallback(monkeypatch):
    monkeypatch.setattr(settings.media, "metadata_default_policy", "tmdb_primary")
    monkeypatch.setattr(settings.media, "metadata_policy_by_profile", {"anime": "bangumi_primary"})
    gateway = MagicMock()
    gateway.policy_for_media = None
    gateway.identify_anchor.return_value = False
    gateway.search.return_value = [
        {
            "title": "测试动画",
            "media_type": "anime",
            "ref": {"provider": "bangumi", "external_id": "486347"},
        }
    ]
    gateway.compose_for_media.return_value = object()
    repo = MagicMock()
    repo.get_transfer_info_by_dest_path.return_value = []
    scraper = Scraper.__new__(Scraper)
    scraper._metadata_gateway = gateway
    scraper._download_history_tmdb = MagicMock(return_value=(None, "", None, None, None))
    media_info = MediaInfo(type=ProviderMediaType.ANIME, title="测试动画", content_profile="anime", begin_season=2)

    with patch("app.media.scraper.TransferRepository", return_value=repo):
        snapshot = scraper._compose_standard_snapshot(
            "/media/动漫/测试动画/Season 2/S02E25.mkv",
            media_info,
        )

    assert snapshot is not None
    assert media_info.anchor_provider == "bangumi"
    assert media_info.anchor_external_id == "486347"
    assert gateway.search.call_args.kwargs["provider"] == "bangumi"
    assert gateway.compose_for_media.call_args.kwargs["anchor_provider"] == "bangumi"
    assert gateway.compose_for_media.call_args.kwargs["policy"] is None
