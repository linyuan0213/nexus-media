from app.indexer.core.result_filter import _is_manga_resource


def test_manga_release_is_rejected():
    assert _is_manga_resource(
        "FX戦士くるみちゃん",
        "",
        "应求 [FX战士久留美][でむにゃん][Vol.01-Vol.06+Chap.31-Chap.36][汉化组]",
    )


def test_anime_release_is_not_manga():
    assert not _is_manga_resource(
        "FX Senshi Kurumi chan S01E01 2026 1080p Baha WEB-DL x264 AAC-AnimeS@ADWeb",
        "",
        "2026年10月新番 FX 战士久留美 / FX戦士くるみちゃん 第01集",
    )
