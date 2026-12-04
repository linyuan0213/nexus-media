"""阿里云 FeiLin 生产 DeviceToken 生成（纯 Python）."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import string
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from typing import Any
from urllib.parse import urlencode

import httpx2

from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_crypto import (
    DEVICE_API_VERSION,
    FORM_CONTENT_TYPE,
    SIGNATURE_METHOD,
    SIGNATURE_VERSION,
    CaptchaProtocolError,
    aes_encrypt_b64,
    device_data,
    sign_params,
)

PLATFORM = "W.10056"
DEFAULT_HEAD = "SG_WEB"
CHECKSUM_SALT = "daye,raolewoba!"
FIELD_COUNT = 155
DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
DEFAULT_INNER_BITS = "11111110111111111111111111"
# 设备 SDK（cloudauth-device）固定凭据；来自 AliyunCaptcha.js 的 _e 配置。
DEVICE_KEY_ID = "DuaneAprqkYsF3nt1yjK29Bf"
DEVICE_KEY_SECRET = "DuanemHmyeE6LXCC46sJEDUw5DTlSZ"
DEVICE_ENDPOINTS = {
    "sgp": "https://cloudauth-device-dualstack.ap-southeast-1.aliyuncs.com",
    "cn": "https://cloudauth-device-dualstack.cn-shanghai.aliyuncs.com",
}
# 生产 field 43 是页面加载相对时间的 13 段设备时间线，不是 epoch 取模。
DEFAULT_LOGS = [
    "10-0",
    "11-117",
    "20-118",
    "23-147",
    "30-148",
    "40-153",
    "41-423",
    "70-424",
    "71-535",
    "80-535",
    "81-536",
    "93-5136",
    "94-5138",
]
DevicePost = Callable[[str, str], Mapping[str, Any]]
_ALNUM = string.ascii_letters + string.digits
_MOBILE_RE = re.compile(r"Mobile|Android|iPhone|iPad|iPod", re.I)
_CHROME_RE = re.compile(r"(?:Chrome|CriOS)/([\d.]+)")
_SAFARI_RE = re.compile(r"Version/([\d.]+).*Mobile")
_WIN_RE = re.compile(r"Windows NT ([\d.]+)")
_IPHONE_RE = re.compile(r"(?:iPhone|CPU) OS ([\d_]+)")
_MAC_RE = re.compile(r"Mac OS X ([\d_]+)")
_EDGE_RE = re.compile(r"Edg/([\d.]+)")


@dataclass
class BrowserProfile:
    platform: str = "Linux x86_64"
    browser: str = "Chrome"
    browser_version: str = "155.0.0.0"
    os_name: str = "Linux"
    os_version: str = "x86_64"
    device_memory: int = 8
    hardware_concurrency: int = 8
    max_touch_points: int = 0
    screen_width: int = 1920
    screen_height: int = 1080
    is_mobile: bool = False
    app_name: str = "saf-captcha"
    uid: str = ""
    field20: str = "1"
    field32: str = "c86c020654e1b680a46eba6a4ebff85d"
    webgl_hash: str = "db7350f4ad5f28c9e2400d624a8eeae8"
    extra_seed: str = "piggo-device-profile"
    inner_bits: str = DEFAULT_INNER_BITS
    has_private_token: bool = True
    has_redemption_record: bool = True
    secure_context: bool = True
    logs: list[str] = field(default_factory=list)

    @classmethod
    def from_user_agent(cls, user_agent: str, **overrides: Any) -> BrowserProfile:
        ua = user_agent or DEFAULT_UA
        browser = "Chrome"
        version = ""
        if match := _EDGE_RE.search(ua):
            browser, version = "Edge", match.group(1)
        elif match := _CHROME_RE.search(ua):
            browser, version = "Chrome", match.group(1)
        elif match := _SAFARI_RE.search(ua):
            browser, version = "Mobile Safari", match.group(1)
        if version and version.count(".") < 3 and browser == "Chrome":
            version = ".".join((version.split(".") + ["0", "0", "0"])[:4])
        os_name, os_version = "Linux", "x86_64"
        if match := _WIN_RE.search(ua):
            os_name, os_version = "Windows", match.group(1).split(".")[0]
        elif match := _IPHONE_RE.search(ua):
            os_name, os_version = "iOS", match.group(1).replace("_", ".")
        elif match := _MAC_RE.search(ua):
            os_name, os_version = "Mac", match.group(1).replace("_", ".")
        values = {
            "platform": "Linux x86_64",
            "browser": browser,
            "browser_version": version or "155.0.0.0",
            "os_name": os_name,
            "os_version": os_version,
            "is_mobile": bool(_MOBILE_RE.search(ua)),
            **overrides,
        }
        allowed = {item.name for item in dataclass_fields(cls)}
        return cls(**{key: value for key, value in values.items() if key in allowed})


def _aes_key(value: str) -> str | bytes:
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        return value
    return decoded if len(decoded) in (16, 24, 32) else value


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _random_alnum(length: int) -> str:
    return "".join(secrets.choice(_ALNUM) for _ in range(length))


def _field88(profile: BrowserProfile) -> str:
    inner = ["0"] * 23
    inner[20] = profile.field20
    inner[21] = "1"
    inner[22] = profile.inner_bits
    return base64.b64encode("#".join(inner).encode()).decode("ascii")


def _default_logs(now_ms: int) -> str:
    """返回与生产同构的 13 段时间线；数值为页面加载后的相对毫秒."""
    _ = now_ms
    return "|".join(DEFAULT_LOGS)


def _default_device_post(
    url: str,
    body: str,
    *,
    timeout: float = 30.0,
    proxy_url: str | None = None,
) -> Mapping[str, Any]:
    with httpx2.Client(timeout=timeout, http2=True, proxy=proxy_url) as client:
        response = client.post(url, content=body, headers={"Content-Type": FORM_CONTENT_TYPE})
        response.raise_for_status()
        payload = response.json()
    return payload if isinstance(payload, Mapping) else {}


def fetch_device_config(
    *,
    prefix: str,
    region: str = "sgp",
    http_post: DevicePost | None = None,
    timeout: float = 30.0,
    proxy_url: str | None = None,
    nonce: str | None = None,
) -> str:
    """调用设备 SDK ``Log1`` 获取 DeviceToken 使用的 DeviceConfig 密文.

    生产 DeviceToken 的 session/timestamp 来自该响应，而不是
    ``InitCaptchaV3`` 响应的 DeviceConfig（两者 session 不同）。
    """
    region_key = "sgp" if str(region or "").strip() == "sgp" else "cn"
    endpoint = DEVICE_ENDPOINTS[region_key]
    params: dict[str, Any] = {
        "AaduaneId": DEVICE_KEY_ID,
        "Version": DEVICE_API_VERSION,
        "SignatureMethod": SIGNATURE_METHOD,
        "SignatureVersion": SIGNATURE_VERSION,
        "Format": "JSON",
        "Action": "Log1",
        "Data": device_data("", prefix, region_key, kind="captcha-front"),
    }
    params["SignatureNonce"] = nonce or str(uuid.uuid4())
    params["Signature"] = sign_params(params, DEVICE_KEY_SECRET)
    post = http_post or (lambda url, body: _default_device_post(url, body, timeout=timeout, proxy_url=proxy_url))
    payload = post(endpoint, urlencode(params))
    result = payload.get("ResultObject") if isinstance(payload, Mapping) else None
    device_config = result.get("DeviceConfig") if isinstance(result, Mapping) else None
    code = str(payload.get("Code") or "") if isinstance(payload, Mapping) else ""
    if not device_config or code not in ("", "200", "Success"):
        raise CaptchaProtocolError(f"设备指纹 Log1 失败: {payload.get('Code') or payload.get('Message') or 'unknown'}")
    return str(device_config)


def upload_device_fingerprint(
    data_b64: str,
    *,
    region: str = "sgp",
    http_post: DevicePost | None = None,
    timeout: float = 30.0,
    proxy_url: str | None = None,
    nonce: str | None = None,
) -> Mapping[str, Any]:
    """调用设备 SDK ``Log2`` 上传完整设备指纹（Data 由设备 SDK 生成）."""
    if not data_b64:
        raise CaptchaProtocolError("Log2 需要非空设备指纹 Data")
    region_key = "sgp" if str(region or "").strip() == "sgp" else "cn"
    params: dict[str, Any] = {
        "AaduaneId": DEVICE_KEY_ID,
        "Version": DEVICE_API_VERSION,
        "SignatureMethod": SIGNATURE_METHOD,
        "SignatureVersion": SIGNATURE_VERSION,
        "Format": "JSON",
        "Action": "Log2",
        "Data": data_b64,
    }
    params["SignatureNonce"] = nonce or str(uuid.uuid4())
    params["Signature"] = sign_params(params, DEVICE_KEY_SECRET)
    post = http_post or (lambda url, body: _default_device_post(url, body, timeout=timeout, proxy_url=proxy_url))
    payload = post(DEVICE_ENDPOINTS[region_key], urlencode(params))
    return payload if isinstance(payload, Mapping) else {}


def build_device_plain(
    device_config: dict[str, str],
    *,
    certify_id: str,
    profile: BrowserProfile,
    init_time_ms: int,
    now_ms: int | None = None,
) -> str:
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    values = [""] * FIELD_COUNT
    values[0] = PLATFORM
    values[5] = profile.platform
    values[6] = profile.browser
    values[7] = profile.browser_version
    values[20] = profile.field20
    values[21] = base64.b64encode(secrets.token_bytes(8)).decode("ascii")
    values[22] = str(profile.device_memory)
    values[32] = profile.field32 or _md5(profile.extra_seed)
    values[34] = str(profile.hardware_concurrency)
    values[36] = profile.os_name
    values[37] = profile.os_version
    values[42] = str(device_config.get("ip") or "")
    values[43] = "|".join(profile.logs) if profile.logs else _default_logs(now)
    values[44] = "true"
    values[47] = f"{profile.screen_height}*{profile.screen_width}"
    values[49] = str(profile.max_touch_points)
    values[67] = profile.app_name
    values[68] = "0"
    values[71] = profile.uid or _random_alnum(40)
    values[72] = str(init_time_ms)
    values[73] = _random_alnum(42)
    values[74] = str(now)
    values[75] = "mobile" if profile.is_mobile else "desktop"
    values[76] = "false"
    values[77] = certify_id
    values[78] = profile.webgl_hash or _md5("aliyun-webgl")
    values[87] = str(device_config.get("timestamp") or init_time_ms)
    values[88] = _field88(profile)
    values[89] = "1" if profile.has_private_token else "0"
    values[90] = "1" if profile.has_redemption_record else "0"
    values[91] = "true" if profile.secure_context else "false"
    values[109] = "0"
    return "#".join(values)


def build_device_token(
    device_config: dict[str, str],
    *,
    certify_id: str,
    init_time_ms: int,
    user_agent: str = "",
    uid: str = "",
    flag: str = "220",
    tail: str | None = None,
    profile: BrowserProfile | None = None,
) -> str:
    key = str(device_config.get("key") or "")
    session = str(device_config.get("session") or "")
    if not key or not session:
        return ""
    profile = profile or BrowserProfile.from_user_agent(user_agent)
    if uid:
        profile.uid = uid
    plain = build_device_plain(
        device_config,
        certify_id=certify_id,
        profile=profile,
        init_time_ms=init_time_ms,
    )
    blob = aes_encrypt_b64(_aes_key(key), plain)
    checksum = tail or _md5(f"{DEFAULT_HEAD}#{session}#{blob}#{flag}#{CHECKSUM_SALT}")
    raw = f"{DEFAULT_HEAD}#{session}#{blob}#{flag}#{checksum}"
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")
