"""浏览器身份策略与解析（领域层）.

站点级指纹策略：
- native：使用 Chrome 节点基线身份（默认，最自洽）
- user：使用提交用户绑定的指纹画像（需与节点能力匹配）
- fixed：使用指定的固定画像（管理员场景）

解析结果区分 native / js_simulated / unsupported。跨平台画像只能通过
``allow_simulated`` 降级为 JS 模拟；当前 Linux+SwiftShader 节点不会把
macOS/Windows 画像当作 native。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

SOURCE_NATIVE = "native"
SOURCE_USER = "user"
SOURCE_FIXED = "fixed"
SOURCE_VALUES = (SOURCE_NATIVE, SOURCE_USER, SOURCE_FIXED)

ON_INCOMPATIBLE_FALLBACK = "fallback_native"
ON_INCOMPATIBLE_REJECT = "reject"
ON_INCOMPATIBLE_VALUES = (ON_INCOMPATIBLE_FALLBACK, ON_INCOMPATIBLE_REJECT)

MODE_NATIVE = "native"
MODE_JS_SIMULATED = "js_simulated"
MODE_UNSUPPORTED = "unsupported"

PLATFORM_LINUX = "linux"
PLATFORM_MACOS = "macos"
PLATFORM_WINDOWS = "windows"
PLATFORM_IOS = "ios"
PLATFORM_ANDROID = "android"
PLATFORM_UNKNOWN = "unknown"

PLATFORM_VALUES = (
    PLATFORM_LINUX,
    PLATFORM_MACOS,
    PLATFORM_WINDOWS,
    PLATFORM_IOS,
    PLATFORM_ANDROID,
    PLATFORM_UNKNOWN,
)


def normalize_source(value: Any) -> str:
    """归一化指纹来源；未知值回退 native（兼容旧站点配置）."""
    text = str(value or "").strip().lower()
    return text if text in SOURCE_VALUES else SOURCE_NATIVE


def normalize_on_incompatible(value: Any) -> str:
    """归一化不匹配策略；未知值回退 fallback_native."""
    text = str(value or "").strip().lower()
    return text if text in ON_INCOMPATIBLE_VALUES else ON_INCOMPATIBLE_FALLBACK


def normalize_platform(value: Any) -> str:
    """归一化平台标识：linux / macos / windows / ios / android / unknown."""
    blob = str(value or "").strip().lower()
    if not blob:
        return PLATFORM_UNKNOWN
    if "iphone" in blob or "ipad" in blob or "ios" in blob:
        return PLATFORM_IOS
    if "android" in blob:
        return PLATFORM_ANDROID
    if "mac" in blob or "darwin" in blob or "osx" in blob:
        return PLATFORM_MACOS
    if "win" in blob:
        return PLATFORM_WINDOWS
    if "linux" in blob or "x11" in blob or "ubuntu" in blob:
        return PLATFORM_LINUX
    return PLATFORM_UNKNOWN


def fingerprint_platform(fingerprint: dict | None) -> str:
    """从指纹字段判断设备平台."""
    fp = fingerprint or {}
    ua = str(fp.get("ua") or "")
    platform = str(fp.get("platform") or "")
    uad = str(fp.get("uad_platform") or "")
    # UA 优先：Android UA 的 navigator.platform 常为 Linux armv8l
    for candidate in (ua, uad, platform):
        normalized = normalize_platform(candidate)
        if normalized != PLATFORM_UNKNOWN:
            return normalized
    return PLATFORM_UNKNOWN


def _note_dict(site_info: dict | None) -> dict:
    note = (site_info or {}).get("note")
    if isinstance(note, str):
        try:
            parsed = json.loads(note)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError, TypeError:
            return {}
    return note if isinstance(note, dict) else {}


@dataclass(frozen=True)
class FingerprintPolicy:
    """站点级指纹策略（默认 native）."""

    source: str = SOURCE_NATIVE
    profile_id: str = ""
    allow_simulated: bool = False
    on_incompatible: str = ON_INCOMPATIBLE_FALLBACK

    @classmethod
    def from_site_info(cls, site_info: dict | None) -> "FingerprintPolicy":
        """从站点运行时配置解析策略；兼容 note 内嵌与旧配置."""
        info = site_info or {}
        note = _note_dict(info)

        def pick(key: str, default: Any = None) -> Any:
            if key in info and info.get(key) is not None:
                return info.get(key)
            if key in note and note.get(key) is not None:
                return note.get(key)
            return default

        allow = pick("fingerprint_allow_simulated", False)
        if isinstance(allow, str):
            allow = allow.strip().lower() in ("y", "yes", "true", "1", "on")
        return cls(
            source=normalize_source(pick("fingerprint_source")),
            profile_id=str(pick("fingerprint_profile_id") or "").strip(),
            allow_simulated=bool(allow),
            on_incompatible=normalize_on_incompatible(pick("fingerprint_on_incompatible")),
        )


@dataclass(frozen=True)
class NodeCapabilities:
    """Chrome 节点自身能力基线."""

    platform: str = PLATFORM_LINUX
    native_profile_id: str | None = None
    native_user_agent: str | None = None
    # 是否支持跨平台 JS 模拟（当前 Linux+SwiftShader 仅能模拟，不算 native）
    supports_js_simulation: bool = True


def node_capabilities_from_config(laboratory: dict | None) -> NodeCapabilities:
    """从 laboratory 配置构造节点能力（不读数据库）."""
    lab = laboratory or {}
    platform = normalize_platform(lab.get("chrome_platform") or PLATFORM_LINUX)
    if platform == PLATFORM_UNKNOWN:
        platform = PLATFORM_LINUX
    native_profile_id = str(lab.get("chrome_native_profile_id") or "").strip() or None
    return NodeCapabilities(platform=platform, native_profile_id=native_profile_id)


@dataclass(frozen=True)
class BoundFingerprint:
    """已保存的指纹画像快照（用户绑定或固定画像）."""

    profile_id: str
    platform: str
    user_id: int | None = None


@dataclass(frozen=True)
class BrowserIdentity:
    """解析后的有效身份."""

    mode: str = MODE_NATIVE
    source: str = SOURCE_NATIVE
    profile_id: str | None = None
    platform: str = PLATFORM_LINUX
    resolved_from: str = "native_baseline"
    reason: str = ""
    allow_simulated: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return self.mode in (MODE_NATIVE, MODE_JS_SIMULATED)


def native_identity(node: NodeCapabilities, *, reason: str = "source_native") -> BrowserIdentity:
    """节点基线身份."""
    return BrowserIdentity(
        mode=MODE_NATIVE,
        source=SOURCE_NATIVE,
        profile_id=node.native_profile_id,
        platform=node.platform,
        resolved_from="native_baseline",
        reason=reason,
    )


def _fallback_or_reject(
    policy: FingerprintPolicy,
    node: NodeCapabilities,
    *,
    reason: str,
    origin: str,
) -> BrowserIdentity:
    """不兼容/缺失画像时按策略回退或拒绝."""
    if policy.on_incompatible == ON_INCOMPATIBLE_REJECT:
        return BrowserIdentity(
            mode=MODE_UNSUPPORTED,
            source=policy.source,
            profile_id=None,
            platform=node.platform,
            resolved_from=origin,
            reason=reason,
            allow_simulated=policy.allow_simulated,
        )
    identity = native_identity(node, reason=reason)
    return BrowserIdentity(
        mode=identity.mode,
        source=policy.source,
        profile_id=identity.profile_id,
        platform=identity.platform,
        resolved_from="fallback_native",
        reason=reason,
        allow_simulated=policy.allow_simulated,
    )


def _evaluate(
    policy: FingerprintPolicy,
    node: NodeCapabilities,
    bound: BoundFingerprint,
    *,
    origin: str,
) -> BrowserIdentity:
    """校验画像平台与节点能力."""
    platform = normalize_platform(bound.platform)
    same_platform = platform != PLATFORM_UNKNOWN and platform == node.platform
    if same_platform:
        return BrowserIdentity(
            mode=MODE_NATIVE,
            source=policy.source,
            profile_id=bound.profile_id,
            platform=platform,
            resolved_from=origin,
            reason="platform_match",
            allow_simulated=policy.allow_simulated,
        )
    if policy.allow_simulated and node.supports_js_simulation:
        return BrowserIdentity(
            mode=MODE_JS_SIMULATED,
            source=policy.source,
            profile_id=bound.profile_id,
            platform=platform,
            resolved_from=origin,
            reason="platform_mismatch_simulated",
            allow_simulated=True,
        )
    return _fallback_or_reject(
        policy,
        node,
        reason=f"platform_mismatch:{platform}!={node.platform}",
        origin=origin,
    )


def resolve_identity(
    policy: FingerprintPolicy,
    *,
    node: NodeCapabilities,
    user_id: int | None = None,
    user_binding: BoundFingerprint | None = None,
    fixed_profile: BoundFingerprint | None = None,
) -> BrowserIdentity:
    """解析站点有效身份（纯函数，不做 IO）.

    - 无用户上下文（后台任务）或 source=native → 节点基线
    - source=user → 用户绑定画像；无绑定/缺失/不兼容按策略处理
    - source=fixed → 指定画像；缺失/未知/不兼容按策略处理
    """
    if policy.source == SOURCE_NATIVE:
        return native_identity(node, reason="source_native")

    if policy.source == SOURCE_USER:
        if user_id is None:
            return native_identity(node, reason="no_user_context")
        if user_binding is None:
            return _fallback_or_reject(policy, node, reason="user_binding_missing", origin="user")
        return _evaluate(policy, node, user_binding, origin="user")

    # fixed
    if not policy.profile_id:
        return _fallback_or_reject(policy, node, reason="fixed_profile_missing", origin="fixed")
    if fixed_profile is None:
        return _fallback_or_reject(policy, node, reason="fixed_profile_unknown", origin="fixed")
    return _evaluate(policy, node, fixed_profile, origin="fixed")
