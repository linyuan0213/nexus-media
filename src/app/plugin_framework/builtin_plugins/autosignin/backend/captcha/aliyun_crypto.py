"""阿里云验证码 3.0 的加密与签名原语."""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import quote

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SIGN_ID = "111jdk439dJJIjd023823201"
SIGN_SECRET = "222aiJodos2938JDdosko2djd82sf0"

AES_IV = "0123456789ABCDEF"
REQ_AES_KEY = "45f8ac1e1de14397"
RES_AES_KEY = "87f879f135f27da7"
FLAG_AES_KEY = "c175a358550d02e2"

APP_VERSION = "W20220202"
PLATFORM = "W.10001.c"
APP_NAME = "saf-captcha"
CAPTCHA_KIND = "captcha-normal"
APP_KEY_SGP = "3795d28242a11619bc25f786f84e53d4"
APP_KEY_CN = "ab034ec0643f91399eb33e062dc7fae1"
API_VERSION = "2023-03-05"
DEVICE_API_VERSION = "2020-10-15"

SIGNATURE_METHOD = "HMAC-SHA1"
SIGNATURE_VERSION = "1.0"

FORM_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=UTF-8"


class CaptchaProtocolError(RuntimeError):
    """阿里云验证码协议错误."""


def _js_encode(value: Any) -> str:
    """等价 encodeURIComponent + ( * -> %2A )."""
    return quote(str(value), safe="-_.!~*'()").replace("*", "%2A")


def sign_params(params: Mapping[str, Any], secret: str = SIGN_SECRET) -> str:
    """计算阿里云 RPC 风格 HMAC-SHA1 签名（Base64）."""
    payload = {key: value for key, value in params.items() if key != "Signature"}
    canonical = "&".join(f"{_js_encode(key)}={_js_encode(payload[key])}" for key in sorted(payload))
    string_to_sign = "POST&%2F&" + _js_encode(canonical)
    digest = hmac.new(
        (secret + "&").encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def aes_encrypt_b64(key: str | bytes, plaintext: str) -> str:
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    raw_key = key.encode("utf-8") if isinstance(key, str) else key
    encryptor = Cipher(algorithms.AES(raw_key), modes.CBC(AES_IV.encode("ascii"))).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


def aes_decrypt_b64(key: str | bytes, ciphertext: str) -> str:
    raw_key = key.encode("utf-8") if isinstance(key, str) else key
    decryptor = Cipher(algorithms.AES(raw_key), modes.CBC(AES_IV.encode("ascii"))).decryptor()
    raw = decryptor.update(base64.b64decode(ciphertext)) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(raw) + unpadder.finalize()).decode("utf-8")


def device_data(
    scene_id: str,
    prefix: str,
    region: str = "sgp",
    kind: str = CAPTCHA_KIND,
) -> str:
    """构造设备数据密文。

    InitCaptchaV3 的 DeviceData 使用 ``captcha-normal``；设备 SDK 的
    ``Log1`` 使用 ``captcha-front`` 且 scene_id 为空。
    """
    app_key = APP_KEY_SGP if region == "sgp" else APP_KEY_CN
    inner_plain = f"{PLATFORM}#{APP_NAME}#{scene_id}#{kind}#{prefix}#{region}"
    inner = aes_encrypt_b64(FLAG_AES_KEY, inner_plain)
    outer = "#".join([app_key, "W", inner, APP_VERSION, "CLOUD", ""])
    return aes_encrypt_b64(REQ_AES_KEY, outer)


def decode_device_config(value: str) -> list[str]:
    """解密初始化响应中的 DeviceConfig，返回按 # 拆分的字段."""
    if not value:
        return []
    return aes_decrypt_b64(RES_AES_KEY, value).split("#")


def utc_timestamp(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
