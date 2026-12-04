"""发布组必须独立于名称提取，避免方括号标题提前 return 后丢失。"""

import pytest

from app.media import meta_info


@pytest.mark.parametrize(
    ("title", "group"),
    [
        (
            "FX Senshi Kurumi chan S01E08 2026 1080p CR WEB-DL H264 AAC-AnimeS@ADWeb",
            "AnimeS@ADWeb",
        ),
        (
            "FX Senshi Kurumi chan S01E08 2026 1080p LINETV WEB-DL H264 AAC-ADWeb",
            "ADWeb",
        ),
        (
            "FX Senshi Kurumi chan S01E08 2026 1080p Baha WEB-DL x264 AAC-AnimeS@ADWeb",
            "AnimeS@ADWeb",
        ),
        (
            "【悠哈璃羽字幕社】[FX战士久留美 / FX Senshi Kurumi-chan][07][1080p HEVC][CHS_JP][简日内嵌]",
            "悠哈璃羽字幕社",
        ),
    ],
)
def test_release_group_extracted(title, group):
    info = meta_info(title=title)
    assert info.resource_team == group


def test_mweb_suffix_not_chan_from_prepared_title():
    info = meta_info(title="FX Fighter Kurumi-chan S01E01 1080p friDay WEB-DL AAC2.0 H.264-MWeb")
    assert info.resource_team == "MWeb"
