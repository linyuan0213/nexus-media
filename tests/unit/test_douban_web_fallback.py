"""豆瓣 Web 客户端：418 时回退匿名请求."""

from dataclasses import dataclass

from app.infrastructure.external.doubanapi.webapi import DoubanWeb


@dataclass
class _Response:
    status_code: int
    text: str
    url: str


class _FakeClient:
    def __init__(self, responses):
        self._responses = responses
        self.calls = []

    def get(self, url=None, auth=None, raise_for_status=True, **_kwargs):
        self.calls.append((url, auth, raise_for_status))
        return self._responses[len(self.calls) - 1]


def test_user_profile_418_falls_back_to_anonymous(monkeypatch):
    html = '<div class="side-info"><div class="side-info-txt"><h3>CC</h3></div></div>'
    client = _FakeClient(
        [
            _Response(418, "I'm a teapot", "https://movie.douban.com/people/1/"),
            _Response(200, html, "https://movie.douban.com/people/1/"),
        ]
    )
    monkeypatch.setattr(DoubanWeb, "_client", client, raising=False)
    info = DoubanWeb.user("expired=1", "1")
    assert info == {"name": "CC"}
    assert len(client.calls) == 2
    assert all(call[2] is False for call in client.calls)


def test_rss_418_returns_empty(monkeypatch):
    client = _FakeClient([_Response(418, "I'm a teapot", "https://www.douban.com/feed/people/1/interests")])
    monkeypatch.setattr(DoubanWeb, "_client", client, raising=False)
    assert DoubanWeb().interests("1") is None
