"""Piggo 阿里云验证码配置获取与纯协议求解编排.

Piggo 的 SceneId / EncryptedSceneId / prefix 由登录后的 WebSocket
`captcha.public` 事件下发；客户端发送 `captcha.ask` 触发。这里实现
完整的握手（ws.hello -> ws.auth -> ws.ready -> captcha.ask）以及
InitCaptchaV3 / data / VerifyCaptchaV3 的串联。

可选 raw 覆盖（便于离线/手工注入）：
- captcha_aliyun / piggo_captcha_config：直接提供 prefix/scene_id/encrypted_scene_id
- captcha_token：跳过求解，直接使用已有 token
- captcha_zlib / captcha_key / captcha_arg / captcha_device_token：覆盖 data 输入
- captcha_device_profile：成对注入已抓取的 DeviceConfig 字段与 Log2 指纹
  （Log2 与 Log1 key/session 绑定，单独注入 log2_data 会触发 F001）
- captcha_protocol=False：禁用纯协议分支
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from websockets.sync.client import connect as ws_connect

from app.infrastructure.http.client import HttpClient
from app.infrastructure.ocr.core import RecognitionTask, TaskType
from app.infrastructure.ocr.providers import RemoteProvider
from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun import (
    AliyunCaptchaClient,
    CaptchaConfig,
    CaptchaProtocolError,
    CaptchaVerifyResult,
    build_final_captcha_token,
    build_verify_captcha_param,
    decode_device_config,
    encode_verify_data,
    upload_captcha_log,
)
from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_device import (
    BrowserProfile,
    fetch_device_config,
    upload_device_fingerprint,
)
from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.feilin import (
    build_device_token,
    resolve_inputs,
    split_device_config,
)

EVENT_HELLO = "ws.hello"
EVENT_AUTH = "ws.auth"
EVENT_READY = "ws.ready"
EVENT_PING = "ping"
EVENT_PONG = "pong"
EVENT_CAPTCHA_ASK = "captcha.ask"
EVENT_CAPTCHA_PUBLIC = "captcha.public"

DEFAULT_WS_PATH = "/ws"
SIGN_PATH = "/v1/web/auth/sign"


def ws_url_for(base_url: str) -> str:
    parsed = urlparse(str(base_url or ""))
    if not parsed.netloc:
        raise CaptchaProtocolError(f"无法解析站点地址: {base_url}")
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{DEFAULT_WS_PATH}"


def parse_captcha_config(payload: Mapping[str, Any]) -> CaptchaConfig | None:
    """解析 captcha.public 或静态配置中的 aliyun 段."""
    data = payload.get("aliyun") if isinstance(payload, Mapping) else None
    data = data if isinstance(data, Mapping) else None
    if data is None:
        return None
    prefix = str(data.get("prefix") or "").strip()
    scene_id = str(data.get("scene_id") or data.get("sceneId") or "").strip()
    encrypted = str(data.get("encrypted_scene_id") or data.get("encryptedSceneId") or "").strip()
    if not (prefix and scene_id and encrypted):
        return None
    turnstile = str(payload.get("turnstile_site_key") or "").strip()
    return CaptchaConfig(
        prefix=prefix,
        scene_id=scene_id,
        encrypted_scene_id=encrypted,
        region="sgp" if data.get("region") == "sgp" else "cn",
        turnstile_site_key=turnstile,
    )


def parse_captcha_public(event: Mapping[str, Any]) -> CaptchaConfig | None:
    data = event.get("data")
    return parse_captcha_config(data if isinstance(data, Mapping) else {})


def jwt_jti(token: str) -> str:
    """读取 SPA Bearer 的 jti；这里只提取声明，不代替服务端验签."""
    try:
        parts = str(token or "").split(".")
        encoded = parts[1]
        encoded += "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")))
    except (IndexError, UnicodeError, ValueError, TypeError) as exc:
        raise CaptchaProtocolError("SPA Bearer 缺少有效 jti") from exc
    jti = str(payload.get("jti") or "").lower() if isinstance(payload, Mapping) else ""
    if not re.fullmatch(r"[a-f0-9]{32}", jti):
        raise CaptchaProtocolError("SPA Bearer 缺少有效 jti")
    return jti


def build_ws_auth(sign: str, socket_id: str, jti: str) -> dict[str, Any]:
    normalized_socket_id = str(socket_id or "").strip().lower()
    digest = hmac.new(
        str(sign).encode("ascii"),
        normalized_socket_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {"event": EVENT_AUTH, "data": {"auth": digest, "jti": str(jti)}}


def _spa_headers(token: str, visitor_id: str, cookie: str, user_agent: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "visitorId": visitor_id,
        "ts": str(int(time.time())),
        "version": "1.0.0",
        "webversion": "1",
        "X-Requested-With": "XMLHttpRequest",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if user_agent:
        headers["User-Agent"] = user_agent
    if cookie:
        headers["Cookie"] = cookie
    return headers


def fetch_spa_sign(
    client: Any,
    base_url: str,
    *,
    token: str,
    visitor_id: str,
    cookie: str = "",
    user_agent: str = "",
) -> str:
    headers = _spa_headers(token, visitor_id, cookie, user_agent)
    url = f"{str(base_url).rstrip('/')}{SIGN_PATH}"
    response = client.get(url, headers=headers, timeout=30)
    if not getattr(response, "is_success", True):
        raise CaptchaProtocolError(f"auth/sign HTTP {getattr(response, 'status_code', '?')}")
    payload = response.json()
    data = payload.get("data") if isinstance(payload, Mapping) else None
    sign = data.get("sign") if isinstance(data, Mapping) else None
    sign = sign or (payload.get("sign") if isinstance(payload, Mapping) else None)
    if not sign:
        raise CaptchaProtocolError("auth/sign 响应缺少 sign")
    return str(sign)


def _ws_headers(cookie: str, user_agent: str) -> list[tuple[str, str]]:
    """匹配浏览器 WS 握手；Bearer 仅用于 ws.auth，不作为额外 HTTP 头."""
    headers: list[tuple[str, str]] = [("Origin", "https://piggo.me")]
    if user_agent:
        headers.append(("User-Agent", user_agent))
    if cookie:
        headers.append(("Cookie", cookie))
    return headers


def fetch_captcha_config(
    *,
    ws_url: str,
    sign: str,
    visitor_id: str,
    token: str,
    cookie: str = "",
    user_agent: str = "",
    proxy_url: str | None = None,
    timeout: float = 20.0,
    connect: Callable[..., Any] | None = None,
) -> CaptchaConfig:
    """连接 Piggo WS 并等待 captcha.public 下发配置."""
    connector = connect or ws_connect
    token_jti = jwt_jti(token)
    kwargs: dict[str, Any] = {
        "additional_headers": _ws_headers(cookie, user_agent),
        "open_timeout": min(timeout, 10.0),
        "close_timeout": 5.0,
        "proxy": proxy_url,
    }
    deadline = time.monotonic() + timeout
    with connector(ws_url, **kwargs) as ws:
        user_auth_sent = False
        asked = False
        ready_kind = ""
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                raw = ws.recv(timeout=remaining)
            except TimeoutError:
                break
            try:
                event = json.loads(raw)
            except TypeError, ValueError:
                continue
            if not isinstance(event, Mapping):
                continue
            name = str(event.get("event") or "")
            if name == EVENT_HELLO:
                socket_id = str((event.get("data") or {}).get("socket_id") or "")
                if socket_id:
                    ws.send(json.dumps(build_ws_auth(sign, socket_id, token_jti)))
                    user_auth_sent = True
            elif name == EVENT_READY:
                ready_kind = str((event.get("data") or {}).get("kind") or "")
                if ready_kind == "user" and user_auth_sent and not asked:
                    ws.send(json.dumps({"event": EVENT_CAPTCHA_ASK}))
                    asked = True
            elif name == EVENT_CAPTCHA_PUBLIC:
                data = event.get("data")
                data = data if isinstance(data, Mapping) else {}
                if not isinstance(data.get("aliyun"), Mapping) and data.get("turnstile_site_key"):
                    raise CaptchaProtocolError("站点使用 Turnstile 人机验证")
                config = parse_captcha_public(event)
                if config is not None:
                    return config
            elif name == EVENT_PING:
                ws.send(json.dumps({"event": EVENT_PONG}))
    raise CaptchaProtocolError(
        "等待 captcha.public 配置超时: "
        f"user_auth_sent={user_auth_sent} ready={ready_kind or 'none'} captcha_asked={asked}"
    )


def _raw_text(raw: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value:
            return str(value).strip()
    return ""


def config_from_raw(raw: Mapping[str, Any]) -> CaptchaConfig | None:
    """读取手工/CookieCloud 注入的验证码配置."""
    for key in ("captcha_aliyun", "aliyun_captcha", "piggo_captcha_config"):
        value = raw.get(key)
        if not isinstance(value, Mapping):
            continue
        candidate = value if isinstance(value.get("aliyun"), Mapping) else {"aliyun": value}
        config = parse_captcha_config(candidate)
        if config is not None:
            return config
    return None


def _puzzle_distance(config: CaptchaConfig, challenge: Any, timeout: float) -> int:
    """下载 Init 拼图并用 nexus-verify 计算缺口距离，不经过浏览器."""
    image = str(challenge.raw.get("Image") or "")
    puzzle = str(challenge.raw.get("PuzzleImage") or "")
    if not image or not puzzle:
        raise CaptchaProtocolError("PUZZLE Init 响应缺少 Image/PuzzleImage")
    host = "static-captcha-sgp.aliyuncs.com" if config.normalized_region() == "sgp" else "static-captcha.aliyuncs.com"
    with HttpClient() as http:
        background = http.get(f"https://{host}/{image.lstrip('/')}", timeout=timeout).content
        slider = http.get(f"https://{host}/{puzzle.lstrip('/')}", timeout=timeout).content
    provider = RemoteProvider(base_url=os.environ.get("NEXUS_VERIFY_URL") or None)
    result = provider.verify(
        RecognitionTask(
            task_type=TaskType.GAP_MATCH,
            image_b64=base64.b64encode(background).decode("ascii"),
            extra={"slider_b64": base64.b64encode(slider).decode("ascii")},
        )
    )
    if not result.distance or result.distance <= 0:
        raise CaptchaProtocolError("nexus-verify 未返回有效滑块距离")
    return int(result.distance)


def _device_profile(raw: Mapping[str, Any]) -> tuple[dict[str, str] | None, str]:
    """读取外部注入的已抓取设备画像（DeviceConfig + Log2 指纹）.

    Log2 指纹与 Log1 的 key/session 绑定；只给 ``captcha_log2_data`` 而使用
    新的 Log1 session 会被风控判为不匹配（F001），因此两者必须成对注入。
    """
    profile = raw.get("captcha_device_profile") or raw.get("aliyun_captcha_device_profile")
    if not isinstance(profile, Mapping):
        return None, ""
    config = profile.get("device_config") or profile.get("deviceConfig") or profile.get("fields")
    fields: dict[str, str] | None = None
    if isinstance(config, Mapping):
        fields = {str(key): str(value) for key, value in config.items()}
    elif isinstance(config, (list, tuple)):
        fields = split_device_config([str(value) for value in config])
    elif isinstance(config, str):
        fields = split_device_config(config)
    if not fields or not fields.get("key") or not fields.get("session"):
        return None, ""
    log2 = str(profile.get("log2_data") or profile.get("log2Data") or "").strip()
    return fields, log2


def solve_piggo_captcha(
    config: CaptchaConfig,
    *,
    visitor_id: str,
    raw: Mapping[str, Any] | None = None,
    http_post: Callable[[str, str], Mapping[str, Any]] | None = None,
    timeout: float = 30.0,
    proxy_url: str | None = None,
    user_agent: str = "",
    cookie: str = "",
) -> str:
    """执行 Init -> data -> Verify，返回 Piggo 签到用 captcha token."""
    overrides = raw or {}
    device_token_override = _raw_text(overrides, "captcha_device_token", "aliyun_captcha_device_token")
    client = AliyunCaptchaClient(
        config,
        http_post=http_post,
        timeout=timeout,
        proxy_url=proxy_url,
    )
    profile_fields, profile_log2 = _device_profile(overrides)
    device_config_enc = ""
    if not device_token_override and profile_fields is None:
        try:
            device_config_enc = fetch_device_config(
                prefix=config.prefix,
                region=config.normalized_region(),
                http_post=http_post,
                timeout=timeout,
                proxy_url=proxy_url,
            )
        except CaptchaProtocolError:
            device_config_enc = ""
    init_start_ms = int(time.time() * 1000)
    challenge = client.init(device_token=device_token_override)
    init_end_ms = int(time.time() * 1000)
    # De.initTime 是 Init 请求开始时间；UploadLog 的 mInit.t 也使用该时刻。
    init_time_ms = init_start_ms
    init_fields = split_device_config(decode_device_config(challenge.device_config))
    fields = profile_fields or (
        split_device_config(decode_device_config(device_config_enc)) if device_config_enc else init_fields
    )
    log2_data = _raw_text(overrides, "captcha_log2_data", "aliyun_captcha_log2_data") or profile_log2
    if log2_data:
        try:
            upload_device_fingerprint(
                log2_data,
                region=config.normalized_region(),
                http_post=http_post,
                timeout=timeout,
                proxy_url=proxy_url,
            )
        except Exception as exc:  # noqa: BLE001 - 设备上传失败不应中断求解
            logger.debug("Piggo Log2 设备指纹上传失败: {}", exc)
    try:
        init_rt_ms = max(650, init_end_ms - init_start_ms)
        js_ms = init_end_ms + 79
        img_ms = js_ms + 2
        upload_captcha_log(
            config,
            challenge.certify_id,
            init_time_ms=init_time_ms,
            dynamicjs_time_ms=js_ms,
            image_time_ms=img_ms,
            ip=fields.get("ip", ""),
            http_post=http_post,
            timeout=timeout,
            proxy_url=proxy_url,
            init_rt_ms=init_rt_ms,
            js_rt_ms=79,
            image_rt_ms=2,
            total_rt_ms=max(init_rt_ms + 81, img_ms - init_time_ms),
        )
    except Exception as exc:  # noqa: BLE001 - 遥测上报失败不应中断求解
        logger.debug("Piggo UploadLog 上报失败: {}", exc)
    distance = None
    if challenge.captcha_type.upper() == "PUZZLE":
        distance = _puzzle_distance(config, challenge, timeout)
    track_start_ms = int(time.time() * 1000)
    track_duration_ms = 5650
    verify_time_ms = track_start_ms + track_duration_ms
    inputs = resolve_inputs(
        fields,
        visitor_id=visitor_id,
        raw=dict(overrides),
        start_time_ms=track_start_ms,
        verify_time_ms=verify_time_ms,
        distance=distance,
        si=_raw_text(overrides, "captcha_si", "aliyun_captcha_si"),
    )
    data_b64 = encode_verify_data(inputs.zlib_b64, inputs.hex_key)
    wait_seconds = (verify_time_ms - int(time.time() * 1000)) / 1000.0
    if wait_seconds > 0:
        time.sleep(wait_seconds)
    # 生产 field 71 是设备 SDK 的 40 位 uid；空值由生成器按会话随机。
    device_uid = _raw_text(overrides, "captcha_uid", "aliyun_captcha_uid")
    profile_overrides: dict[str, Any] = {}
    for source, target, cast in (
        ("captcha_screen_width", "screen_width", int),
        ("captcha_screen_height", "screen_height", int),
        ("captcha_field32", "field32", str),
        ("captcha_webgl", "webgl_hash", str),
        ("captcha_platform", "platform", str),
        ("captcha_os_name", "os_name", str),
        ("captcha_os_version", "os_version", str),
        ("captcha_browser_version", "browser_version", str),
    ):
        value = _raw_text(overrides, source, f"aliyun_{source}")
        if value:
            try:
                profile_overrides[target] = cast(value)
            except TypeError, ValueError:
                continue
    profile = BrowserProfile.from_user_agent(user_agent, **profile_overrides)
    device_token = device_token_override or build_device_token(
        fields,
        inputs.track_payload,
        certify_id=challenge.certify_id,
        start_time_ms=init_time_ms,
        user_agent=user_agent,
        uid=device_uid,
        flag=_raw_text(overrides, "captcha_flag", "aliyun_captcha_flag") or "981",
        profile=profile,
    )
    verify_param = build_verify_captcha_param(
        config.scene_id,
        challenge.certify_id,
        device_token,
        data_b64,
    )
    verified: CaptchaVerifyResult = client.verify(challenge.certify_id, verify_param)
    if not verified.verify_result:
        raise CaptchaProtocolError(f"验证码未通过: {verified.verify_code or 'unknown'}")
    if not verified.certify_id:
        verified = CaptchaVerifyResult(
            verify_result=verified.verify_result,
            verify_code=verified.verify_code,
            certify_id=challenge.certify_id,
            security_token=verified.security_token,
            raw=verified.raw,
        )
    return build_final_captcha_token(verified, config.scene_id)
