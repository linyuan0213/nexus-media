"""ServerChan 消息渠道插件测试：manifest 依赖、SendKey 路由与校验、消息发送及生命周期."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

serverchan_sdk = pytest.importorskip("serverchan_sdk")

from app.plugin_framework.builtin_plugins.msg_serverchan.backend.message_client import ServerChan  # noqa: E402
from app.plugin_framework.builtin_plugins.msg_serverchan.backend.plugin import MsgServerChanPlugin  # noqa: E402

MANIFEST_PATH = Path("src/app/plugin_framework/builtin_plugins/msg_serverchan/manifest.json")

MAX_KEY = "scx-12345-AbCdEfGhIjKlMnOpQrStUvWx"
SC3_KEY = "sctp12345tAbCdEf"
TURBO_KEY = "SCT12345TAbCdEf"


def _mock_ok_response():
    resp = MagicMock()
    resp.json.return_value = {"code": 0, "message": "success"}
    return resp


class TestServerChanManifestAndSchema:
    def test_manifest_requires_serverchan_sdk_v1_2_0_or_higher(self):
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        deps = manifest["backend"]["dependencies"]
        assert "serverchan-sdk>=1.2.0" in deps

    def test_config_schema_mentions_max_sc3_and_turbo(self):
        schema = ServerChan.config_schema
        assert schema is not None
        fields = {f.id: f for f in schema.fields}
        assert "sckey" in fields
        sckey_field = fields["sckey"]
        assert "scx-" in sckey_field.placeholder
        assert "sctp" in sckey_field.placeholder
        assert "SCT" in sckey_field.placeholder
        assert "Max" in sckey_field.tooltip
        assert "https://doc.max.ft07.com/" in sckey_field.tooltip


class TestServerChanSendRouting:
    @pytest.mark.parametrize(
        ("sendkey", "expected_url"),
        [
            (MAX_KEY, f"https://12345.max.ft07.com/{MAX_KEY}.send"),
            (SC3_KEY, f"https://12345.push.ft07.com/send/{SC3_KEY}.send"),
            (TURBO_KEY, f"https://sctapi.ftqq.com/{TURBO_KEY}.send"),
        ],
    )
    def test_send_msg_routes_to_expected_endpoint(self, sendkey: str, expected_url: str):
        client = ServerChan({"sckey": sendkey})
        with patch.object(serverchan_sdk.requests, "post", return_value=_mock_ok_response()) as mock_post:
            ok, msg = client.send_msg(
                title="入库完成",
                text="第一行\n第二行",
                image="https://example.com/poster.jpg",
                url="https://example.com/detail/1",
            )

        assert ok is True
        assert msg == "success"
        mock_post.assert_called_once()
        called_url = mock_post.call_args.args[0]
        called_kwargs = mock_post.call_args.kwargs
        assert called_url == expected_url
        assert called_kwargs["headers"] == {"Content-Type": "application/json;charset=utf-8"}
        assert called_kwargs["json"]["title"] == "入库完成"
        assert called_kwargs["json"]["tags"] == "NEXUS_MEDIA"
        assert "![封面图片](https://example.com/poster.jpg)" in called_kwargs["json"]["desp"]
        assert "[查看详情](https://example.com/detail/1)" in called_kwargs["json"]["desp"]

    def test_send_msg_preserves_case_and_strips_whitespace(self):
        client = ServerChan({"sckey": f"  {MAX_KEY}  "})
        with patch.object(serverchan_sdk.requests, "post", return_value=_mock_ok_response()) as mock_post:
            ok, _ = client.send_msg(title="测试", text="内容")

        assert ok is True
        assert mock_post.call_args.args[0] == f"https://12345.max.ft07.com/{MAX_KEY}.send"

    def test_send_list_msg_routes_max_key_with_payload(self):
        media = SimpleNamespace(
            get_message_image=lambda: "https://example.com/cover.jpg",
            get_title_string=lambda: "三体",
            get_type_string=lambda: "电视剧",
            get_vote_string=lambda: "8.7",
            get_detail_url=lambda: "https://example.com/media/1",
        )
        client = ServerChan({"sckey": MAX_KEY})
        with patch.object(serverchan_sdk.requests, "post", return_value=_mock_ok_response()) as mock_post:
            ok, msg = client.send_list_msg([media], title="媒体推荐")

        assert ok is True
        assert msg == "success"
        mock_post.assert_called_once()
        assert mock_post.call_args.args[0] == f"https://12345.max.ft07.com/{MAX_KEY}.send"
        assert mock_post.call_args.kwargs["headers"] == {"Content-Type": "application/json;charset=utf-8"}
        assert mock_post.call_args.kwargs["json"]["title"] == "媒体推荐"
        assert mock_post.call_args.kwargs["json"]["tags"] == "NEXUS_MEDIA"
        assert "**1. 三体**" in mock_post.call_args.kwargs["json"]["desp"]

    @pytest.mark.parametrize("invalid_key", ["scx-0-abc", "scx-abc-def", "scx-1-", "scx-1"])
    def test_invalid_scx_key_fails_explicitly_without_fallback_or_leak(self, invalid_key: str):
        client = ServerChan({"sckey": invalid_key})
        with patch.object(serverchan_sdk.requests, "post") as mock_post:
            ok, err = client.send_msg(title="测试", text="内容")

        assert ok is False
        assert err
        assert invalid_key not in err
        assert "sctapi.ftqq.com" not in err
        mock_post.assert_not_called()

    @pytest.mark.parametrize("invalid_key", ["scx-0-abc", "scx-abc-def", "scx-1-", "scx-1"])
    def test_send_list_msg_invalid_scx_key_fails_without_fallback_or_leak(self, invalid_key: str):
        media = SimpleNamespace(get_title_string=lambda: "三体")
        client = ServerChan({"sckey": invalid_key})
        with patch.object(serverchan_sdk.requests, "post") as mock_post:
            ok, err = client.send_list_msg([media], title="媒体推荐")

        assert ok is False
        assert err
        assert invalid_key not in err
        assert "sctapi.ftqq.com" not in err
        mock_post.assert_not_called()

    def test_whitespace_only_sckey_rejected_without_network_call(self):
        client = ServerChan({"sckey": "   "})
        with patch.object(serverchan_sdk.requests, "post") as mock_post:
            ok, err = client.send_msg(title="测试", text="内容")

        assert ok is False
        assert err == "参数未配置"
        mock_post.assert_not_called()

    def test_send_msg_propagates_api_error_code(self):
        resp = MagicMock()
        resp.json.return_value = {"code": 40001, "message": "invalid token"}
        client = ServerChan({"sckey": MAX_KEY})
        with patch.object(serverchan_sdk.requests, "post", return_value=resp):
            ok, err = client.send_msg(title="测试", text="内容")

        assert ok is False
        assert err == "invalid token"


class TestMsgServerChanLifecycle:
    def test_on_enable_registers_and_reloads(self):
        plugin = MsgServerChanPlugin(MagicMock(), message=MagicMock())
        with patch("app.plugin_framework.builtin_plugins.msg_serverchan.backend.plugin.register") as mock_reg:
            plugin.on_enable()
            mock_reg.assert_called_once_with(ServerChan)
            plugin._message.reload_by_type.assert_called_once_with("serverchan")

    def test_on_disable_disables_and_unregisters(self):
        plugin = MsgServerChanPlugin(MagicMock(), message=MagicMock())
        with (
            patch("app.plugin_framework.builtin_plugins.msg_serverchan.backend.plugin.unregister") as mock_unreg,
            patch(
                "app.plugin_framework.builtin_plugins.msg_serverchan.backend.plugin.disable_channel_record"
            ) as mock_disable,
        ):
            plugin.on_disable()
            mock_disable.assert_called_once_with(plugin._message, "serverchan")
            mock_unreg.assert_called_once_with("serverchan")
