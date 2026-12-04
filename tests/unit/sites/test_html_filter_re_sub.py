"""站点 HTML 字段过滤器：re_sub."""

from app.sites.search.api_searcher import ApiSiteSearcher


def test_re_sub_removes_trailing_numeric_suffix():
    value = ApiSiteSearcher._apply_filters(
        "标题 1080p WEB-DL |47",
        [{"name": "re_sub", "args": [r"\s*\|\d+$", ""]}],
    )
    assert value == "标题 1080p WEB-DL"


def test_re_sub_keeps_leading_pipe():
    value = ApiSiteSearcher._apply_filters(
        "A | B",
        [{"name": "re_sub", "args": [r"\s*\|\d+$", ""]}],
    )
    assert value == "A | B"
