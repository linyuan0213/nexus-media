"""FnOS 媒体库分类和图片代理回归测试。"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.mediaserver.client.fnos import FnOS


@pytest.fixture(autouse=True)
def clear_library_image_cache():
    FnOS.get_libraries_image.cache_clear()
    yield
    FnOS.get_libraries_image.cache_clear()


def _fnos_client() -> tuple[FnOS, MagicMock]:
    client = FnOS.__new__(FnOS)
    api = MagicMock()
    client._fnos = api
    client._host = "http://fnos.local/"
    client._play_host = "http://fnos.local/"
    client._libraries = []
    return client, api


def _image_response(
    *,
    status_code: int = 200,
    content_type: str = "image/jpeg",
    content: bytes = b"poster",
    payload: dict | None = None,
):
    return SimpleNamespace(
        status_code=status_code,
        headers={"Content-Type": content_type},
        content=content,
        json=MagicMock(return_value=payload or {}),
    )


def test_get_libraries_includes_mix_category_as_anime():
    client, api = _fnos_client()
    api.get_library_list.return_value = [
        {"guid": "movie-lib", "title": "电影", "category": "Movie", "posters": ["/movie.jpg"]},
        {"guid": "tv-lib", "title": "电视剧", "category": "TV", "posters": ["/tv.jpg"]},
        {"guid": "mix-lib", "title": "番剧", "category": "Mix", "posters": ["/mix.jpg"]},
        {"guid": "music-lib", "title": "音乐", "category": "Music", "posters": ["/music.jpg"]},
    ]

    with patch.object(FnOS, "get_nt_image_url", new=staticmethod(lambda url: f"proxy:{url}")):
        libraries = client.get_libraries()

    assert [(item["id"], item["type"]) for item in libraries] == [
        ("movie-lib", "movie"),
        ("tv-lib", "tv"),
        ("mix-lib", "anime"),
    ]
    assert libraries[2]["image_list"] == ["proxy:http://fnos.local/v/api/v1/sys/img/mix.jpg"]


def test_download_image_returns_image_bytes():
    client, api = _fnos_client()
    api.get_auth_cookie.return_value = {"Trim-MC-token": "token"}
    api._http_client.get.return_value = _image_response()

    assert client.download_image("http://fnos.local/v/api/v1/sys/img/cover.jpg") == b"poster"
    api._http_client.get.assert_called_once_with(
        "http://fnos.local/v/api/v1/sys/img/cover.jpg",
        cookies={"Trim-MC-token": "token"},
    )
    api.refresh_auth_cookie.assert_not_called()


@pytest.mark.parametrize(
    "failure_response",
    [
        _image_response(
            content_type="application/json; charset=utf-8",
            content=b'{"code":-2,"msg":"Auth Failed"}',
            payload={"code": -2, "msg": "Auth Failed"},
        ),
        _image_response(status_code=401, content_type="text/plain", content=b""),
    ],
    ids=["json-auth-failure", "http-401"],
)
def test_download_image_refreshes_auth_and_retries(failure_response):
    client, api = _fnos_client()
    api.get_auth_cookie.return_value = {"Trim-MC-token": "old"}
    api.refresh_auth_cookie.return_value = {"Trim-MC-token": "new"}
    api._http_client.get.side_effect = [failure_response, _image_response()]

    assert client.download_image("http://fnos.local/v/api/v1/sys/img/cover.jpg") == b"poster"
    api.refresh_auth_cookie.assert_called_once_with()
    assert api._http_client.get.call_args_list[1].kwargs["cookies"] == {"Trim-MC-token": "new"}


def test_download_image_rejects_non_image_json_response():
    client, api = _fnos_client()
    api.get_auth_cookie.return_value = {"Trim-MC-token": "token"}
    api._http_client.get.return_value = _image_response(
        content_type="application/json",
        content=b'{"code":0,"msg":"not an image"}',
        payload={"code": 0, "msg": "not an image"},
    )

    assert client.download_image("http://fnos.local/v/api/v1/sys/img/cover.jpg") is None
    api.refresh_auth_cookie.assert_not_called()
