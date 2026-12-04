"""观众站点：搜索列表页兜底与关键字段配置回归."""

import json
from pathlib import Path

from app.sites.config.site_definition import SiteDefinition
from app.sites.search.html_searcher import HtmlSiteSearcher


def _config():
    return json.loads(Path("config/sites/html/audiences.json").read_text(encoding="utf-8"))


def test_audiences_browse_url_uses_search_path():
    site = SiteDefinition.from_dict(_config())
    searcher = HtmlSiteSearcher(site, None, {"domain": "https://audiences.me"})
    assert searcher._browse_url() == "https://audiences.me/torrents.php"


def test_audiences_category_and_free_deadline_fields():
    fields = _config()["html"]["torrents"]["fields"]
    assert fields["category"]["filters"] == [{"name": "querystring", "args": ["cat"]}]
    assert "default_value" not in fields["free_deadline"]
    assert fields["free_deadline"]["selector"] == "img.pro_free,img.pro_free2up"
