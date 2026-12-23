"""媒体服务器 play_host 动态主机与内部图片地址测试。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.mediaserver.client._base import _IMediaClient
from app.mediaserver.client.emby import Emby
from app.mediaserver.client.fnos import FnOS
from app.mediaserver.client.jellyfin import Jellyfin
from app.mediaserver.client.plex import Plex


def test_normalize_play_host_supports_dynamic_placeholders():
    host = "http://172.17.0.1:5666/"

    assert _IMediaClient.normalize_play_host("{host}:5666", host) == "http://{host}:5666/"
    assert _IMediaClient.normalize_play_host("{scheme}://{host}:5666", host) == "{scheme}://{host}:5666/"
    assert _IMediaClient.normalize_play_host("media.local:8096", host) == "http://media.local:8096/"
    assert _IMediaClient.normalize_play_host("https://media.example.com", host) == "https://media.example.com/"
    assert _IMediaClient.normalize_play_host(None, host) == host


@pytest.mark.parametrize(
    ("client_cls", "port", "expected"),
    [
        (Emby, 8096, "{scheme}://{host}:8096/"),
        (Jellyfin, 8096, "{scheme}://{host}:8096/"),
        (FnOS, 5666, "{scheme}://{host}:5666/"),
        (Plex, 32400, "{scheme}://{host}:32400/web/index.html"),
    ],
)
def test_clients_preserve_dynamic_play_host(client_cls, port, expected):
    client = client_cls.__new__(client_cls)
    client._client_config = {
        "host": f"http://172.17.0.1:{port}",
        "play_host": f"{{scheme}}://{{host}}:{port}",
    }
    if client_cls is Plex:
        client.init_config()
    else:
        client._refresh()

    assert client._play_host == expected


def test_play_urls_keep_dynamic_placeholders():
    emby = Emby.__new__(Emby)
    emby._play_host = "http://{host}:8096/"
    emby._serverid = "emby-server"

    jellyfin = Jellyfin.__new__(Jellyfin)
    jellyfin._play_host = "http://{host}:8096/"
    jellyfin._serverid = "jellyfin-server"

    fnos = FnOS.__new__(FnOS)
    fnos._play_host = "http://{host}:5666/"

    plex = Plex.__new__(Plex)
    plex._play_host = "http://{host}:32400/web/index.html"
    plex._plex = SimpleNamespace(machineIdentifier="plex-server")

    assert emby.get_play_url("item-1") == (
        "http://{host}:8096/web/index.html#!/item?id=item-1&context=home&serverId=emby-server"
    )
    assert jellyfin.get_play_url("item-1") == (
        "http://{host}:8096/web/index.html#!/details?id=item-1&serverId=jellyfin-server"
    )
    assert fnos.get_play_url("episode-1", libtype="TV") == "http://{host}:5666/v/tv/episode/episode-1"
    assert plex.get_play_url("item-1") == ("http://{host}:32400/web/index.html#!/server/plex-server/details?key=item-1")


def test_static_play_host_falls_back_to_server_host_for_placeholders():
    assert _IMediaClient.get_static_play_host("http://{host}:8096/", "http://172.17.0.1:8096/") == (
        "http://172.17.0.1:8096/"
    )
    assert _IMediaClient.get_static_play_host("https://media.example.com/", "http://172.17.0.1:8096/") == (
        "https://media.example.com/"
    )


@pytest.mark.parametrize("client_cls", [Emby, Jellyfin])
def test_remote_image_ignores_dynamic_play_host_placeholder(client_cls):
    client = client_cls.__new__(client_cls)
    client._host = "http://172.17.0.1:8096/"
    client._play_host = "http://{host}:8096/"
    client._apikey = "key"

    with patch.object(client_cls, "get_nt_image_url", return_value="proxied") as proxy:
        result = client.get_local_image_by_id("item-1", remote=True)

    assert result == "proxied"
    proxy.assert_called_once_with(
        url="http://172.17.0.1:8096/Items/item-1/Images/Primary",
        remote=True,
    )
