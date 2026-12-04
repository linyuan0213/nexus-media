"""阿里云验证码 3.0 的请求构造与响应解析."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_crypto import (
    API_VERSION,
    SIGN_ID,
    SIGNATURE_METHOD,
    SIGNATURE_VERSION,
    CaptchaProtocolError,
    device_data,
    sign_params,
    utc_timestamp,
)
from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_data_gen import generate_data

INIT_ACTION = "InitCaptchaV3"
VERIFY_ACTION = "VerifyCaptchaV3"

_EXPECTED_CODE = ("", "Success")


@dataclass
class CaptchaConfig:
    scene_id: str
    encrypted_scene_id: str
    prefix: str
    region: str = "sgp"
    turnstile_site_key: str = ""

    def normalized_region(self) -> str:
        return "sgp" if str(self.region or "").strip() == "sgp" else "cn"


@dataclass
class CaptchaChallenge:
    certify_id: str
    static_path: str = ""
    captcha_type: str = ""
    device_config: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class CaptchaVerifyResult:
    verify_result: bool
    verify_code: str = ""
    certify_id: str = ""
    security_token: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


def _base_params(action: str, now: datetime | None = None) -> dict[str, Any]:
    return {
        "AaduaneId": SIGN_ID,
        "SignatureMethod": SIGNATURE_METHOD,
        "SignatureVersion": SIGNATURE_VERSION,
        "Format": "JSON",
        "Timestamp": utc_timestamp(now),
        "Version": API_VERSION,
        "Action": action,
    }


def build_init_params(
    config: CaptchaConfig,
    *,
    device_token: str = "",
    device_data_value: str = "",
    now: datetime | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    params = _base_params(INIT_ACTION, now)
    params.update(
        {
            "SceneId": config.scene_id,
            "Language": "cn",
            "Mode": "embed",
            "EncryptedSceneId": config.encrypted_scene_id,
        }
    )
    if device_token:
        params["DeviceToken"] = device_token
    else:
        params["DeviceData"] = device_data_value or device_data(
            config.scene_id,
            config.prefix,
            config.normalized_region(),
        )
    params["SignatureNonce"] = nonce or str(uuid.uuid4())
    params["Signature"] = sign_params(params)
    return params


def build_verify_captcha_param(
    scene_id: str,
    certify_id: str,
    device_token: str,
    data_b64: str,
) -> str:
    payload = {
        "sceneId": scene_id,
        "certifyId": certify_id,
        "deviceToken": device_token,
        "data": data_b64,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_verify_params(
    config: CaptchaConfig,
    certify_id: str,
    captcha_verify_param: str,
    *,
    now: datetime | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    params = _base_params(VERIFY_ACTION, now)
    params.update(
        {
            "SceneId": config.scene_id,
            "CertifyId": certify_id,
            "CaptchaVerifyParam": captcha_verify_param,
            "EncryptedSceneId": config.encrypted_scene_id,
        }
    )
    params["SignatureNonce"] = nonce or str(uuid.uuid4())
    params["Signature"] = sign_params(params)
    return params


def parse_init_response(payload: Mapping[str, Any]) -> CaptchaChallenge:
    if not payload.get("Success") or str(payload.get("Code") or "") not in _EXPECTED_CODE:
        raise CaptchaProtocolError(f"InitCaptchaV3 失败: {payload.get('Code') or payload.get('Message') or payload}")
    certify_id = str(payload.get("CertifyId") or "")
    if not certify_id:
        raise CaptchaProtocolError("InitCaptchaV3 响应缺少 CertifyId")
    return CaptchaChallenge(
        certify_id=certify_id,
        static_path=str(payload.get("StaticPath") or ""),
        captcha_type=str(payload.get("CaptchaType") or ""),
        device_config=str(payload.get("DeviceConfig") or ""),
        raw=dict(payload),
    )


def parse_verify_response(payload: Mapping[str, Any]) -> CaptchaVerifyResult:
    if not payload.get("Success") or str(payload.get("Code") or "") not in _EXPECTED_CODE:
        raise CaptchaProtocolError(f"VerifyCaptchaV3 失败: {payload.get('Code') or payload.get('Message') or payload}")
    result = payload.get("Result")
    result = result if isinstance(result, Mapping) else {}
    return CaptchaVerifyResult(
        verify_result=bool(result.get("VerifyResult")),
        verify_code=str(result.get("VerifyCode") or ""),
        certify_id=str(result.get("certifyId") or result.get("CertifyId") or ""),
        security_token=str(result.get("securityToken") or ""),
        raw=dict(payload),
    )


def build_final_captcha_token(verified: CaptchaVerifyResult, scene_id: str) -> str:
    """生成 Piggo 签到请求需要的 captcha 字段（Base64 JSON）."""
    payload = {
        "certifyId": verified.certify_id or "",
        "sceneId": scene_id,
        "isSign": True,
    }
    if verified.security_token:
        payload["securityToken"] = verified.security_token
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def encode_verify_data(zlib_b64: str, hex_key: str) -> str:
    """把 data 生成器输出编码为 CaptchaVerifyParam.data（btoa 语义）."""
    return base64.b64encode(generate_data(zlib_b64, hex_key)).decode("ascii")
