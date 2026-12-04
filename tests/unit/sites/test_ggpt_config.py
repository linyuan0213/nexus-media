"""GGPT NexusPHP 站点配置：列表字段与下载链接回归。"""

import json
from pathlib import Path

from app.sites.config.site_definition import SiteDefinition
from app.sites.search.html_searcher import HtmlSiteSearcher

_HTML = """
<html><body>
<table class="torrents">
  <tr>
    <td class="rowfollow"><a href="?cat=401"><img alt="PC游戏" /></a></td>
    <td class="rowfollow"><table class="torrentname"><tr>
      <td class="embedded">
        <a title="Slime Rancher 2 v1.3.0-RUNE"
           href="details.php?id=18532&amp;hit=1"><b>Slime Rancher 2 v1.3.0-RUNE</b></a>
        <img class="pro_free" src="pic/trans.gif" />
        <font color="#0000FF">剩余时间：<span title="2026-11-24 06:28:48">2天</span></font>
      </td>
      <td class="embedded"><a href="download.php?id=18532">下载</a></td>
    </tr></table></td>
    <td class="rowfollow">0</td>
    <td class="rowfollow"><span title="2026-11-21 06:28:48">1小时</span></td>
    <td class="rowfollow">5.21<br/>GB</td>
    <td class="rowfollow">18</td>
    <td class="rowfollow">1</td>
    <td class="rowfollow">20</td>
  </tr>
</table>
</body></html>
"""


def test_ggpt_config_parses_list_row():
    cfg = json.loads(Path("config/sites/html/ggpt.json").read_text(encoding="utf-8"))
    site = SiteDefinition.from_dict(cfg)
    searcher = HtmlSiteSearcher(site, None, {"domain": "https://www.gamegamept.com"})
    items = searcher._parse_html(_HTML, is_browse=False)

    assert len(items) == 1
    item = items[0]
    assert item["id"] == "18532"
    assert item["title"] == "Slime Rancher 2 v1.3.0-RUNE"
    assert item["enclosure"].endswith("/download.php?id=18532")
    assert item["page_url"].endswith("/details.php?id=18532&hit=1")
    assert item["date"] == "2026-11-21 06:28:48"
    assert item["downloadvolumefactor"] == 0
