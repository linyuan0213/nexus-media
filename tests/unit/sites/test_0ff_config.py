"""0ff 新页面结构：列表字段选择器回归."""

import json
from pathlib import Path

from app.sites.config.site_definition import SiteDefinition
from app.sites.search.html_searcher import HtmlSiteSearcher

_HTML = """
<html><body>
<table class="torrents">
  <tr>
    <td class="colhead">类型</td><td class="colhead">标题</td><td class="colhead"></td>
    <td class="colhead"></td><td class="colhead"></td><td class="colhead"></td>
    <td class="colhead"></td><td class="colhead"></td><td class="colhead">发布者</td>
  </tr>
  <tr>
    <td class="rowfollow"><a href="?cat=402"><img alt="TV" /></a></td>
    <td class="rowfollow"><table class="torrentname"><tr>
      <td class="embedded">
        <a title="Flame Bride 2024" href="details.php?id=1&amp;hit=1"><b>Flame Bride 2024</b></a>
        <img class="pro_free" src="pic/trans.gif" />
        <font color="#0000FF">剩余时间：<span title="2026-11-28 11:51:34">6天23时</span></font>
        <span style="background-color:#48D1CC" title="内含中字资源！">中字</span>
      </td>
      <td class="embedded"><span data-imdbid="tt1">8.0</span></td>
      <td class="embedded"><a href="download.php?id=1">下载</a></td>
    </tr></table></td>
    <td class="rowfollow">0</td>
    <td class="rowfollow"><span title="2026-11-21 11:00:00">1小时</span></td>
    <td class="rowfollow">9.07<br/>GB</td>
    <td class="rowfollow">32</td>
    <td class="rowfollow">0</td>
    <td class="rowfollow">335</td>
    <td class="rowfollow">uploader</td>
  </tr>
  <tr>
    <td class="rowfollow"><a href="?cat=401"><img alt="Movie" /></a></td>
    <td class="rowfollow"><table class="torrentname"><tr>
      <td class="embedded">
        <a title="Tampopo 1985" href="details.php?id=2&amp;hit=1"><b>Tampopo 1985</b></a>
      </td>
      <td class="embedded"><span data-imdbid="tt2">7.9</span></td>
      <td class="embedded"><a href="download.php?id=2">下载</a></td>
    </tr></table></td>
    <td class="rowfollow">0</td>
    <td class="rowfollow"><span title="2025-07-02 14:27:28">1年4月</span></td>
    <td class="rowfollow">9.07<br/>GB</td>
    <td class="rowfollow">1</td>
    <td class="rowfollow">0</td>
    <td class="rowfollow">2</td>
    <td class="rowfollow">uploader2</td>
  </tr>
</table>
</body></html>
"""


def _parse():
    cfg = json.loads(Path("config/sites/html/0ff.json").read_text(encoding="utf-8"))
    site = SiteDefinition.from_dict(cfg)
    searcher = HtmlSiteSearcher(site, None, {"domain": "https://pt.0ff.cc"})
    return searcher._parse_html(_HTML, is_browse=False)


def test_free_row_fields():
    items = _parse()
    assert len(items) == 2
    free = items[0]
    assert free["category"] == "402"
    assert free["title"] == "Flame Bride 2024"
    assert free["size"] == int(9.07 * 1024**3)
    assert free["seeders"] == "32"
    assert free["leechers"] == "0"
    assert free["grabs"] == "335"
    assert free["date"] == "2026-11-21 11:00:00"
    assert free["downloadvolumefactor"] == 0
    assert free["free_deadline"] == "2026-11-28 11:51:34"
    assert free["tags"] == "中字"
    assert free["labels"] == "中字"


def test_normal_row_has_no_free_deadline():
    normal = _parse()[1]
    assert normal["category"] == "401"
    assert normal["downloadvolumefactor"] == 1
    assert not normal.get("free_deadline")
    assert normal["date"] == "2025-07-02 14:27:28"
