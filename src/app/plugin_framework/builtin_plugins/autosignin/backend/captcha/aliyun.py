"""阿里云验证码 3.0 纯协议客户端（InitCaptchaV3 / VerifyCaptchaV3）.

加密/签名原语见 ``aliyun_crypto``，请求构造/响应解析见 ``aliyun_protocol``。
本模块保留稳定的公共导入面并提供可注入传输的协议客户端。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx2

from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_crypto import (
    AES_IV,
    API_VERSION,
    APP_KEY_CN,
    APP_KEY_SGP,
    APP_NAME,
    APP_VERSION,
    CAPTCHA_KIND,
    DEVICE_API_VERSION,
    FLAG_AES_KEY,
    FORM_CONTENT_TYPE,
    PLATFORM,
    REQ_AES_KEY,
    RES_AES_KEY,
    SIGN_ID,
    SIGN_SECRET,
    SIGNATURE_METHOD,
    SIGNATURE_VERSION,
    CaptchaProtocolError,
    aes_decrypt_b64,
    aes_encrypt_b64,
    decode_device_config,
    device_data,
    sign_params,
    utc_timestamp,
)
from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_protocol import (
    INIT_ACTION,
    VERIFY_ACTION,
    CaptchaChallenge,
    CaptchaConfig,
    CaptchaVerifyResult,
    build_final_captcha_token,
    build_init_params,
    build_verify_captcha_param,
    build_verify_params,
    encode_verify_data,
    parse_init_response,
    parse_verify_response,
)

__all__ = [
    "AES_IV",
    "API_VERSION",
    "APP_KEY_CN",
    "APP_KEY_SGP",
    "APP_NAME",
    "APP_VERSION",
    "CAPTCHA_KIND",
    "DEVICE_API_VERSION",
    "FLAG_AES_KEY",
    "FORM_CONTENT_TYPE",
    "INIT_ACTION",
    "PLATFORM",
    "REQ_AES_KEY",
    "RES_AES_KEY",
    "SIGNATURE_METHOD",
    "SIGNATURE_VERSION",
    "SIGN_ID",
    "SIGN_SECRET",
    "VERIFY_ACTION",
    "AliyunCaptchaClient",
    "CaptchaChallenge",
    "CaptchaConfig",
    "CaptchaProtocolError",
    "CaptchaVerifyResult",
    "aes_decrypt_b64",
    "aes_encrypt_b64",
    "build_final_captcha_token",
    "build_init_params",
    "build_verify_captcha_param",
    "build_verify_params",
    "decode_device_config",
    "device_data",
    "encode_verify_data",
    "parse_init_response",
    "parse_verify_response",
    "sign_params",
    "utc_timestamp",
]

_ENDPOINTS: dict[str, dict[str, tuple[str, ...]]] = {
    "sgp": {
        "init": (
            "https://captcha-open-southeast.aliyuncs.com",
            "https://captcha-open-southeast-b.aliyuncs.com",
        ),
        "verify": (
            "https://captcha-open-southeast.aliyuncs.com",
            "https://captcha-open-southeast-b.aliyuncs.com",
        ),
    },
    "cn": {
        "init": (
            "https://captcha-open.aliyuncs.com",
            "https://captcha-open-b.aliyuncs.com",
        ),
        "verify": (
            "https://captcha-open.aliyuncs.com",
            "https://captcha-open-b.aliyuncs.com",
        ),
    },
}

PostForm = Callable[[str, str], Mapping[str, Any]]


def _hosts(region: str, action: str, prefix: str) -> list[str]:
    region_key = "sgp" if region == "sgp" else "cn"
    hosts = _ENDPOINTS[region_key][action]
    suffix = "-verify" if action == "verify" else ""
    return [f"https://{prefix}{suffix}.{host.split('://', 1)[1]}/" for host in hosts]


def _default_post_form(url: str, body: str, *, timeout: float = 30.0, proxy_url: str | None = None) -> Any:
    with httpx2.Client(timeout=timeout, http2=True, proxy=proxy_url) as client:
        response = client.post(url, content=body, headers={"Content-Type": FORM_CONTENT_TYPE})
        response.raise_for_status()
        return response.json()


UPLOAD_LOG_HOSTS = {
    "sgp": "https://upload.captcha-open-southeast.aliyuncs.com/",
    "cn": "https://upload.captcha-open.aliyuncs.com/",
}


def upload_captcha_log(
    config: CaptchaConfig,
    certify_id: str,
    *,
    init_time_ms: int,
    dynamicjs_time_ms: int,
    image_time_ms: int,
    ip: str = "",
    http_post: PostForm | None = None,
    timeout: float = 30.0,
    proxy_url: str | None = None,
    nonce: str | None = None,
    init_rt_ms: int | None = None,
    js_rt_ms: int = 79,
    image_rt_ms: int = 2,
    total_rt_ms: int | None = None,
) -> Mapping[str, Any]:
    """上报 Init/动态JS/图片加载时间线（``UploadLog``）.

    生产浏览器在 Init 之后、Verify 之前调用该接口；缺失会提高风控评分。
    ``mInit.rt`` 是 Init 请求自身耗时，不能等同于到 dynamicJS 的间隔；
    生产样本约为 720ms，``js.rt``/``pImg.rt`` 分别约 79ms/2ms。
    """
    init_ms = max(0, int(init_time_ms))
    js_ms = max(init_ms, int(dynamicjs_time_ms))
    img_ms = max(js_ms, int(image_time_ms))
    init_rt = max(1, int(init_rt_ms)) if init_rt_ms is not None else max(1, js_ms - init_ms)
    log = {
        "sId": config.scene_id,
        "pfx": config.prefix,
        "ip": ip,
        "mInit": {"t": init_ms, "s": True, "msg": "INIT_SUCCESS", "rt": init_rt},
        "hst": "captcha-open-southeast.aliyuncs.com",
        "cId": certify_id,
        "js": {"t": js_ms, "s": True, "msg": "DYNAMICJS_LOADED", "rt": max(1, int(js_rt_ms))},
        "pImg": {"t": img_ms, "s": True, "msg": "IMAGE_LOADED", "rt": max(1, int(image_rt_ms))},
        "rt": max(1, int(total_rt_ms)) if total_rt_ms is not None else max(1, img_ms - init_ms),
    }
    params: dict[str, Any] = {
        "AaduaneId": SIGN_ID,
        "SignatureMethod": SIGNATURE_METHOD,
        "SignatureVersion": SIGNATURE_VERSION,
        "Format": "JSON",
        "Timestamp": utc_timestamp(),
        "Version": API_VERSION,
        "Action": "UploadLog",
        "log": json.dumps(log, ensure_ascii=False, separators=(",", ":")),
    }
    params["SignatureNonce"] = nonce or str(uuid.uuid4())
    params["Signature"] = sign_params(params)
    region = "sgp" if config.normalized_region() == "sgp" else "cn"
    url = UPLOAD_LOG_HOSTS[region]
    body = urlencode(dict(params), quote_via=quote, safe="")
    post = http_post or (lambda target, data: _default_post_form(target, data, timeout=timeout, proxy_url=proxy_url))
    payload = post(url, body)
    return payload if isinstance(payload, Mapping) else {}


class AliyunCaptchaClient:
    """阿里云验证码 3.0 客户端，HTTP 传输可注入以便离线测试."""

    def __init__(
        self,
        config: CaptchaConfig,
        *,
        http_post: PostForm | None = None,
        timeout: float = 30.0,
        proxy_url: str | None = None,
    ):
        self.config = config
        self._http_post = http_post or (
            lambda url, body: _default_post_form(url, body, timeout=timeout, proxy_url=proxy_url)
        )
        self.timeout = timeout

    def endpoints(self) -> tuple[list[str], list[str]]:
        region = self.config.normalized_region()
        return (
            _hosts(region, "init", self.config.prefix),
            _hosts(region, "verify", self.config.prefix),
        )

    def _request(self, urls: list[str], params: Mapping[str, Any]) -> Mapping[str, Any]:
        body = urlencode(dict(params), quote_via=quote, safe="")
        last_error: Exception | None = None
        for url in urls:
            try:
                payload = self._http_post(url, body)
                if isinstance(payload, Mapping):
                    return payload
                raise CaptchaProtocolError(f"响应不是 JSON 对象: {url}")
            except Exception as exc:  # noqa: BLE001 - 依次尝试备用域名
                last_error = exc
        raise CaptchaProtocolError(f"验证码请求全部失败: {last_error}")

    def init(
        self,
        *,
        device_token: str = "",
        device_data_value: str = "",
        now: datetime | None = None,
        nonce: str | None = None,
    ) -> CaptchaChallenge:
        init_urls, _ = self.endpoints()
        params = build_init_params(
            self.config,
            device_token=device_token,
            device_data_value=device_data_value,
            now=now,
            nonce=nonce,
        )
        return parse_init_response(self._request(init_urls, params))

    def verify(
        self,
        certify_id: str,
        captcha_verify_param: str,
        *,
        now: datetime | None = None,
        nonce: str | None = None,
    ) -> CaptchaVerifyResult:
        _, verify_urls = self.endpoints()
        params = build_verify_params(
            self.config,
            certify_id,
            captcha_verify_param,
            now=now,
            nonce=nonce,
        )
        return parse_verify_response(self._request(verify_urls, params))
