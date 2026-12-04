import datetime
from typing import Any

from lxml import etree

import log
from app.infrastructure.cache_system import lru_cache_with_ttl
from app.infrastructure.http.auth import CookieAuth
from app.infrastructure.http.client import HttpClient
from app.infrastructure.http.config import HttpClientConfig
from app.utils import ExceptionUtils


class DoubanWeb:
    _movie_base = "https://movie.douban.com"
    _rss_base = "https://www.douban.com"
    _search_base = "https://search.douban.com"
    _page_limit = 50
    _timout = 5
    _user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    _weburls = {
        # 详情
        "detail": f"{_movie_base}/subject/%s",
        # 正在热映
        "nowplaying": f"{_movie_base}/cinema/nowplaying",
        # 即将上映
        "later": f"{_movie_base}/cinema/later",
        # 看过
        "collect": f"{_movie_base}/people/%s/collect?start=%s&sort=time&rating=all&filter=all&mode=grid",
        # 想看
        "wish": f"{_movie_base}/people/%s/wish?start=%s&sort=time&rating=all&filter=all&mode=grid",
        # 在看
        "do": f"{_movie_base}/people/%s/do?start=%s&sort=time&rating=all&filter=all&mode=grid",
        # 搜索
        "search": f"{_search_base}/movie/subject_search?search_text=%s",
        # TOP 250
        "top250": f"{_movie_base}/top250",
        # 用户名称
        "user": f"{_movie_base}/people/%s/",
        # 用户动态 RSS
        "rss": f"{_rss_base}/feed/people/%s/interests",
    }

    _webparsers = {
        "detail": {
            "title": "//span[@property='v:itemreviewed']/text()",
            "year": "//div[@id='content']//span[@class='year']/text()",
            "intro": "//span[@property='v:summary']/text()",
            "cover": "//div[@id='mainpic']//img/@src",
            "rate": "//strong[@property='v:average']/text()",
            "imdb": "//div[@id='info']/span[contains(text(), 'IMDb:')]/following-sibling::text()",
            "season": "//div[@id='info']/span[contains(text(), '季数')]/following-sibling::text()",
            "episode_num": "//div[@id='info']/span[contains(text(), '集数')]/following-sibling::text()",
        },
        "nowplaying": {
            "list": "//div[@id='nowplaying']//ul[@class='lists']/li",
            "item": {
                "id": "./@data-subject",
                "title": "./@data-title",
                "rate": "./@data-score",
                "cover": "./li[@class='poster']/a/img/@src",
                "year": "./@data-release",
            },
        },
        "later": {
            "list": "//div[@id='showing-soon']/div",
            "item": {
                "id": "./@data-subject",
                "title": "./div[@class='intro']/h3/a/text()]",
                "cover": "./a[class='thumb']/img/@src",
                "url": "./div[@class='intro']/h3/a/@href",
            },
        },
        "top250": {
            "list": "//ol[@class='grid_view']/li",
            "dates": "//div[@class='info']//span[@class='date']/text()",
            "item": {
                "title": "./div[@class='item']/div[@class='pic']/a/img/@alt",
                "cover": "./div[@class='item']/div[@class='pic']/a/img/@src",
                "url": "./div[@class='item']/div[@class='pic']/a/@href",
            },
        },
        "collect": {
            "list": "//div[@class='grid-view']/div[contains(@class, 'item')]",
            "dates": "//div[@class='info']//span[@class='date']/text()",
            "item": {
                "title": "./div[@class='info']/ul/li[@class='title']/a/em/text()",
                "cover": "./div[@class='pic']/a/img/@src",
                "url": "./div[@class='info']/ul/li[@class='title']/a/@href",
            },
        },
        "wish": {
            "list": "//div[@class='grid-view']/div[contains(@class, 'item')]",
            "item": {
                "title": "./div[@class='info']/ul/li[@class='title']/a/em/text()",
                "cover": "./div[@class='pic']/a/img/@src",
                "url": "./div[@class='info']/ul/li[@class='title']/a/@href",
                "date": "./div[@class='info']//span[@class='date']/text()",
            },
        },
        "do": {
            "list": "//div[@class='grid-view']/div[contains(@class, 'item')]",
            "item": {
                "title": "./div[@class='info']/ul/li[@class='title']/a/em/text()",
                "cover": "./div[@class='pic']/a/img/@src",
                "url": "./div[@class='info']/ul/li[@class='title']/a/@href",
            },
        },
        "search": {
            "list": "//div[@class='item-root']",
            "item": {
                "title": "./div[@class='title']/a/text()",
                "url": "./div[@class='detail']/div[@class='title']/a/@href",
                "cover": "./a/img[class='cover']/@src",
                "intro": "./div[@class='detail']/div[@class='meta abstract']/text()",
                "rate": "./div[@class='detail']/div[@class='rating']/span[@class='rating_nums']/text()",
                "actor": "./div[@class='detail']/div[@class='meta abstract_2']/text()",
            },
        },
        "user": {"name": "//div[@class='side-info']/div[@class='side-info-txt']/h3/text()"},
    }

    _jsonurls = {
        # 最新电影
        "movie_new": f"{_movie_base}/j/search_subjects?type=movie&tag=最新&page_limit={_page_limit}&page_start=%s",
        # 热门电影
        "movie_hot": f"{_movie_base}/j/search_subjects?type=movie&tag=热门&page_limit={_page_limit}&page_start=%s",
        # 高分电影
        "movie_rate": f"{_movie_base}/j/search_subjects?type=movie&tag=豆瓣高分&page_limit={_page_limit}&page_start=%s",
        # 热门电视剧
        "tv_hot": f"{_movie_base}/j/search_subjects?type=tv&tag=热门&page_limit={_page_limit}&page_start=%s",
        # 热门动漫
        "anime_hot": f"{_movie_base}/j/search_subjects?type=tv&tag=日本动画&page_limit={_page_limit}&page_start=%s",
        # 热门综艺
        "variety_hot": f"{_movie_base}/j/search_subjects?type=tv&tag=综艺&page_limit={_page_limit}&page_start=%s",
    }

    def __int__(self, cookie=None):
        pass

    @classmethod
    def _get_client(cls) -> HttpClient:
        if not hasattr(cls, "_client"):
            cls._client = HttpClient(
                config=HttpClientConfig(
                    timeout=cls._timout,
                    default_headers={
                        "User-Agent": cls._user_agent,
                        "Accept-Language": "zh-CN,zh;q=0.9",
                    },
                )
            )
        return cls._client

    @classmethod
    def __invoke_web(cls, url, cookie, *kwargs):
        req_url = cls._weburls.get(url)
        if not req_url:
            return None
        request_url = req_url % kwargs
        client = cls._get_client()
        response = client.get(url=request_url, auth=CookieAuth(cookie), raise_for_status=False)
        text = response.text
        rejected = response.status_code in {403, 418} or (
            cookie and ("禁止访问" in text or "/misc/sorry" in str(response.url))
        )
        if cookie and rejected:
            log.warn("[Douban]配置的 Cookie 被豆瓣拒绝，自动改用匿名请求")
            text = client.get(url=request_url, auth=CookieAuth(None), raise_for_status=False).text
        return text

    @classmethod
    def __invoke_json(cls, url, *kwargs):
        req_url = cls._jsonurls.get(url)
        if not req_url:
            return None
        req = cls._get_client().get(url=req_url % kwargs)
        return req.json()

    @classmethod
    def __invoke_rss(cls, url, *kwargs):
        req_url = cls._weburls.get(url)
        if not req_url:
            return None
        response = cls._get_client().get(url=req_url % kwargs, raise_for_status=False)
        if response.status_code in {403, 418}:
            log.warn(f"[Douban]RSS 请求被拒绝: HTTP {response.status_code}")
            return None
        return response.text

    @staticmethod
    def __get_json(json):
        if not json:
            return None
        return json.get("subjects")

    @classmethod
    def __get_rss_list(cls, xml):
        if not xml:
            return None

        try:
            tree = etree.XML(xml.encode("utf-8"))
        except etree.XMLSyntaxError, TypeError, ValueError:
            return None
        items: Any = tree.xpath("//item")
        if not items:
            return None
        result = []
        for item in items:
            title = str(item.xpath("./title/text()")[0])[2:]
            dtype = str(item.xpath("./title/text()")[0])[:2]
            link = str(item.xpath("./link/text()")[0])
            pub_date = str(item.xpath(".//pubDate/text()")[0])
            date = datetime.datetime.strptime(pub_date, "%a, %d %b %Y %H:%M:%S %Z")
            new_date = date.strftime("%Y-%m-%d")

            dtype_map = {"想看": "wish", "看过": "collect", "在看": "do"}
            dtype = dtype_map.get(dtype, "collect")

            if "movie" in link:
                obj = {
                    "title": title,
                    "url": link,
                    "date": new_date,
                    "type": dtype,
                }
                result.append(obj)
        return result

    @classmethod
    def __get_list(cls, url, html):
        if not url or not html:
            return None
        xpaths = cls._webparsers.get(url)
        if not xpaths:
            return None
        items: Any = etree.HTML(html).xpath(xpaths.get("list"))
        if not items:
            return None
        result = []
        for item in items:
            obj = {}
            for key, value in xpaths.get("item").items():
                text: Any = item.xpath(value)
                if text:
                    obj[key] = str(text[0])
            if obj:
                result.append(obj)
        return result

    @classmethod
    def __get_obj(cls, url, html):
        if not url or not html:
            return None
        xpaths = cls._webparsers.get(url)
        if not xpaths:
            return None
        obj = {}
        for key, value in xpaths.items():
            try:
                text: Any = etree.HTML(html).xpath(value)
                if text:
                    obj[key] = str(text[0])
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        return obj

    @classmethod
    @lru_cache_with_ttl(maxsize=256, ttl=3600)
    def detail(cls, cookie, doubanid):
        """
        查询详情
        """
        return cls.__get_obj("detail", cls.__invoke_web("detail", cookie, doubanid))

    @classmethod
    def set_interest(cls, cookie: str, doubanid: str, interest: str) -> tuple[bool, str]:
        """标记豆瓣在看/看过；需要登录态 Cookie。"""
        if interest not in {"do", "collect", "wish"}:
            return False, "无效的豆瓣状态"
        if not cookie:
            return False, "未配置豆瓣 Cookie"
        ck = ""
        for part in cookie.split(";"):
            key, _, value = part.strip().partition("=")
            if key == "ck":
                ck = value
                break
        try:
            response = cls._get_client().post(
                f"https://movie.douban.com/j/subject/{doubanid}/interest",
                auth=CookieAuth(cookie),
                headers={
                    "Referer": f"https://movie.douban.com/subject/{doubanid}/",
                    "X-Requested-With": "XMLHttpRequest",
                },
                data={
                    "ck": ck,
                    "interest": interest,
                    "rating": "",
                    "foldcollect": "F",
                    "tags": "",
                    "comment": "",
                    "share_cascade": "",
                },
            )
            result = response.json()
            if isinstance(result, dict) and result.get("r") == 0:
                return True, "豆瓣状态已更新"
            return False, str(result)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    @classmethod
    @lru_cache_with_ttl(maxsize=10, ttl=3600)
    def user(cls, cookie, userid):
        """
        查询用户信息
        """
        return cls.__get_obj("user", cls.__invoke_web("user", cookie, userid))

    def nowplaying(self, cookie):
        """
        正在热映
        """
        return self.__get_list("nowplaying", self.__invoke_web("nowplaying", cookie))

    def later(self, cookie):
        """
        即将上映
        """
        return self.__get_list("later", self.__invoke_web("later", cookie))

    def collect(self, cookie, userid, start=0):
        """
        看过
        """
        return self.__get_list("collect", self.__invoke_web("collect", cookie, userid, start))

    def wish(self, cookie, userid, start=0):
        """
        想看
        """
        return self.__get_list("wish", self.__invoke_web("wish", cookie, userid, start))

    def do(self, cookie, userid, start=0):
        """
        在看
        """
        return self.__get_list("do", self.__invoke_web("do", cookie, userid, start))

    def interests(self, userid):
        """
        动态
        """
        return self.__get_rss_list(self.__invoke_rss("rss", userid))

    def wish_in_interests(self, userid):
        """
        想看
        """
        return list(filter(lambda x: x.get("type") == "wish", self.interests(userid) or []))

    def do_in_interests(self, userid):
        """
        在看
        """
        return list(filter(lambda x: x.get("type") == "do", self.interests(userid) or []))

    def collect_in_interests(self, userid):
        """
        看过
        """
        return list(filter(lambda x: x.get("type") == "collect", self.interests(userid) or []))

    def search(self, cookie, keyword):
        """
        搜索
        """
        return self.__get_list("search", self.__invoke_web("search", cookie, keyword))

    def top250(self, cookie):
        """
        TOP 250
        """
        return self.__get_list("top250", self.__invoke_web("top250", cookie))

    def movie_new(self, start=0):
        """
        最新电影
        """
        return self.__get_json(self.__invoke_json("movie_new", start))

    def movie_hot(self, start=0):
        """
        热门电影
        """
        return self.__get_json(self.__invoke_json("movie_hot", start))

    def movie_rate(self, start=0):
        """
        高分电影
        """
        return self.__get_json(self.__invoke_json("movie_rate", start))

    def tv_hot(self, start=0):
        """
        热门电视剧
        """
        return self.__get_json(self.__invoke_json("tv_hot", start))

    def anime_hot(self, start=0):
        """
        热门动漫
        """
        return self.__get_json(self.__invoke_json("anime_hot", start))

    def variety_hot(self, start=0):
        """
        热门综艺
        """
        return self.__get_json(self.__invoke_json("variety_hot", start))
