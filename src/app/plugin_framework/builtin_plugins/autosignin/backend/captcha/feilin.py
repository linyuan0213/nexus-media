"""FeiLin 轨迹负载与阿里云 data 生成输入（纯 Python）.

FeiLin 的 data 输入结构已通过解压真实 zlib 样本确认：

    <32hex>{"TrackList":{...},"TrackStartTime":ms,"VerifyTime":ms,"arg":"<b64>"}

`aliyun_data_gen.generate_data` 需要该结构的 zlib Base64 与 dynamicJS
构建级因子。DeviceConfig key 只用于 DeviceToken AES，不参与 data；
visitorId 是 32 位十六进制，可直接作为轨道前缀。
"""

from __future__ import annotations

import base64
import json
import math
import random
import secrets
import time
import zlib
from dataclasses import dataclass
from typing import Any

from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_data_gen import DATA_SESSION_FACTOR
from app.plugin_framework.builtin_plugins.autosignin.backend.captcha.aliyun_device import (
    build_device_token as build_production_device_token,
)

TRACK_FIELDS = ("mc", "tc", "mu", "te", "mp", "tmv", "mm", "ks", "fi", "si")
DEFAULT_DEVICE_TOKEN_FLAG = "220"


@dataclass
class FeiLinInputs:
    zlib_b64: str
    hex_key: str
    track_payload: str = ""


def _as_int(value: Any, fallback: int) -> int:
    try:
        number = int(value)
    except TypeError, ValueError:
        return fallback
    return number if number > 0 else fallback


def build_track_payload(
    *,
    prefix: str,
    start_time_ms: int | None = None,
    verify_time_ms: int | None = None,
    arg: str = "",
    tracks: dict[str, Any] | None = None,
    x_pos: str = "",
    slide_pos: str = "",
) -> str:
    now = int(time.time() * 1000)
    start = _as_int(start_time_ms, now)
    verify = _as_int(verify_time_ms, max(start, now))
    track_list: dict[str, Any] = {name: "" for name in TRACK_FIELDS}
    if isinstance(tracks, dict):
        track_list.update({key: value for key, value in tracks.items() if key in TRACK_FIELDS})
    track_list["startTime"] = start
    payload: dict[str, Any] = {
        "TrackList": track_list,
        "TrackStartTime": start,
        "VerifyTime": verify,
    }
    if x_pos:
        payload["xPos"] = str(x_pos)
    if slide_pos:
        payload["slidePos"] = str(slide_pos)
    payload["arg"] = arg
    return str(prefix) + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


GEAR_A = 0.00355027
GEAR_B = 0.076973
LAYOUT_SI = "873,1680,962,869,962,962,1050,49.60317462663952,1680"


def slide_pos_for_x(x_pos: int) -> int:
    """反解官方组件 xPos = a*slide^2 + b*slide 的指针位移."""
    target = max(0, int(x_pos))
    if target == 0:
        return 0
    return int(round((-GEAR_B + math.sqrt(GEAR_B * GEAR_B + 4 * GEAR_A * target)) / (2 * GEAR_A)))


def _bezier(p0, p1, p2, p3, count):
    points = []
    for index in range(count + 1):
        t = index / count
        u = 1 - t
        x = u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0]
        y = u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1]
        points.append((x, y, t))
    return points


def build_bezier_slide(slide_pos: int, duration_ms: int = 5650, si: str = "") -> tuple[dict[str, str], str]:
    """按生产成功样本结构生成轨迹；slide_pos 为指针水平位移.

    成功样本的关键时间线（相对 TrackStartTime）::

        26..1242    spawn -> 点击图片
        1368..3266  点击 -> 按住滑块
        3266        按下（mc/mm）
        3482        开始拖动（mp/mm）
        3498..5081  88 个水平移动点
        5648        松开（mu）
        5665        指针离开

    ``mm`` 必须保持时间单调；早期实现把 3266..5081 的全部拖动点又拼到
    3482 后面，产生时间倒序，容易被行为风控判为异常。
    """
    slide = max(1, int(slide_pos))
    rng = random.Random(secrets.randbits(64))
    drag_x, drag_y = 291, 605
    click_x = 317 + rng.randint(-1, 1)
    click_y = 481 + rng.randint(-1, 1)
    end_x = drag_x + slide
    end_y = drag_y - rng.randint(10, 12)
    start_x, start_y = 462 + rng.randint(-4, 4), 505 + rng.randint(-4, 4)
    post_x, post_y = end_x + rng.randint(70, 80), end_y + rng.randint(84, 94)

    def jitter(value, amp=0.5):
        return value + rng.uniform(-amp, amp)

    mp: list[tuple[float, float, float]] = []
    # phase 1: spawn -> image click (26..1242ms), 130 points
    seg = _bezier(
        (start_x, start_y),
        (start_x - 45, start_y + 12),
        (click_x + 70, click_y - 18),
        (click_x, click_y),
        129,
    )
    for index, (x, y, t) in enumerate(seg):
        elapsed = 26 + (1242 - 26) * t + (rng.uniform(-2, 2) if index else 0)
        mp.append((jitter(x), jitter(y), elapsed))
    # phase 2: hold -> drag start (1368..3266ms), 132 points
    seg = _bezier((click_x, click_y), (click_x - 55, click_y + 75), (drag_x + 55, drag_y - 62), (drag_x, drag_y), 131)
    for index, (x, y, t) in enumerate(seg):
        elapsed = 1368 + (3266 - 1368) * t + (rng.uniform(-3, 3) if index else 0)
        mp.append((jitter(x), jitter(y), elapsed))
    # phase 3: 3482 hold point + 88 movement points 3498..5081ms
    over = slide * rng.uniform(1.01, 1.04)
    move_points: list[tuple[float, float, float]] = []
    move_count = 87
    for index in range(1, move_count + 1):
        t = index / move_count
        if t <= 0.86:
            frac = t / 0.86
            x = drag_x + over * frac * frac * (3 - 2 * frac)
            y = drag_y + (end_y - drag_y) * frac
        else:
            frac = (t - 0.86) / 0.14
            x = drag_x + over + (slide - over) * frac
            y = end_y + rng.uniform(-1.5, 1.5)
        elapsed = 3498 + (5081 - 3498) * (index - 1) / (move_count - 1)
        move_points.append((jitter(x, 0.7), jitter(y, 0.7), elapsed + rng.uniform(-3, 3)))
    mp.append((float(drag_x), float(drag_y), 3482.0))
    mp.extend(move_points)
    mp.sort(key=lambda item: item[2])
    mp_text = "|".join(f"{round(x)},{round(y)},{int(t)},1" for x, y, t in mp) + "|"
    mm_points = (
        [(drag_x, drag_y, 3266), (drag_x, drag_y, 3482)]
        + move_points
        + [
            (end_x, end_y, 5648),
            (post_x, post_y, 5665),
        ]
    )
    mm_text = "|".join(f"{round(x)},{round(y)},{int(t)},1" for x, y, t in mm_points) + "|"
    mc_text = f"{round(click_x)},{round(click_y)},1242, ,1|{drag_x},{drag_y},3266, ,1|"
    mu_text = f"{round(click_x)},{round(click_y)},1368, ,1|{end_x},{end_y},5648, ,1|"
    tracks = {
        "mc": mc_text,
        "tc": "",
        "mu": mu_text,
        "te": "",
        "mp": mp_text,
        "tmv": "",
        "mm": mm_text,
        "ks": "",
        "fi": "",
        "si": si or LAYOUT_SI,
    }
    arg = base64.b64encode(secrets.token_bytes(10)).decode("ascii")
    return tracks, arg


def compress_track_payload(payload: str) -> str:
    return base64.b64encode(zlib.compress(payload.encode("utf-8"))).decode("ascii")


def _raw_text(raw: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value:
            return str(value).strip()
    return ""


def split_device_config(value: str | list[str]) -> dict[str, str]:
    """把 DeviceConfig 明文（或已拆分字段）转成具名字段，缺失时返回空串."""
    parts = value if isinstance(value, list) else str(value or "").split("#")
    parts = [str(part) for part in parts]
    return {
        "key": parts[0] if len(parts) > 0 else "",
        "switch": parts[1] if len(parts) > 1 else "",
        "session": parts[2] if len(parts) > 2 else "",
        "version": parts[3] if len(parts) > 3 else "",
        "timestamp": parts[7] if len(parts) > 7 else "",
        "ip": parts[8] if len(parts) > 8 else "",
    }


def resolve_inputs(
    device_config: dict[str, str],
    *,
    visitor_id: str,
    raw: dict[str, Any] | None = None,
    start_time_ms: int | None = None,
    verify_time_ms: int | None = None,
    distance: int | None = None,
    si: str = "",
) -> FeiLinInputs:
    """解析 data 生成输入；优先使用 raw 覆盖，其次由 DeviceConfig 派生."""
    overrides = raw or {}
    zlib_override = _raw_text(overrides, "captcha_zlib", "aliyun_captcha_zlib", "captcha_data_zlib")
    key_override = _raw_text(overrides, "captcha_key", "aliyun_captcha_key", "captcha_data_key")
    payload_override = _raw_text(overrides, "captcha_track", "aliyun_captcha_track")
    arg_override = _raw_text(overrides, "captcha_arg", "aliyun_captcha_arg")

    hex_key = key_override or DATA_SESSION_FACTOR
    if zlib_override:
        return FeiLinInputs(zlib_b64=zlib_override, hex_key=hex_key, track_payload=payload_override)

    prefix = str(visitor_id or "").strip().lower()
    if distance is not None:
        prefix = secrets.token_hex(16)
    elif len(prefix) != 32 or any(char not in "0123456789abcdef" for char in prefix):
        prefix = secrets.token_hex(16)
    tracks: dict[str, str] | None = None
    slide_arg = ""
    x_pos = ""
    slide_pos = ""
    if distance is not None:
        x_pos_value = max(0, int(distance))
        slide_value = slide_pos_for_x(x_pos_value)
        tracks, slide_arg = build_bezier_slide(slide_value, si=si)
        x_pos = str(x_pos_value)
        slide_pos = str(slide_value)
    payload = payload_override or build_track_payload(
        prefix=prefix,
        start_time_ms=start_time_ms,
        verify_time_ms=verify_time_ms,
        arg=arg_override or slide_arg or base64.b64encode(secrets.token_bytes(8)).decode("ascii"),
        tracks=tracks,
        x_pos=x_pos,
        slide_pos=slide_pos,
    )
    return FeiLinInputs(
        zlib_b64=compress_track_payload(payload),
        hex_key=hex_key,
        track_payload=payload,
    )


def build_device_token(
    device_config: dict[str, str],
    track_payload: str,
    *,
    flag: str = DEFAULT_DEVICE_TOKEN_FLAG,
    tail: str | None = None,
    certify_id: str = "",
    start_time_ms: int | None = None,
    user_agent: str = "",
    uid: str = "",
    profile: Any = None,
) -> str:
    """按生产 FeiLin 155 字段结构生成 DeviceToken."""
    return build_production_device_token(
        device_config,
        certify_id=certify_id,
        init_time_ms=start_time_ms or int(time.time() * 1000),
        flag=flag,
        tail=tail,
        user_agent=user_agent,
        uid=uid,
        profile=profile,
    )
