"""浏览器身份解析服务：站点策略 + 节点能力 + 用户绑定画像."""

from __future__ import annotations

import hashlib
import json
import time
from threading import Lock

import httpx2

import log
from app.core.settings import settings
from app.db.repositories.browser_fingerprint_repository import BrowserFingerprintRepository
from app.domain.browser_identity import (
    MODE_UNSUPPORTED,
    SOURCE_FIXED,
    SOURCE_USER,
    BoundFingerprint,
    BrowserIdentity,
    FingerprintPolicy,
    NodeCapabilities,
    node_capabilities_from_config,
    normalize_platform,
    resolve_identity,
)
from app.utils.browser_mode import get_chrome_api_key
from app.utils.fingerprint_headers import fingerprint_to_browser_headers


def _laboratory() -> dict:
    return settings.get("laboratory") or {}


def _native_profile_id(cap: dict) -> str:
    payload = json.dumps(cap, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]
    platform = str(cap.get("platform") or "linux").lower()
    arch = str(cap.get("arch") or "unknown").lower()
    version = str(cap.get("chrome_version") or "0").split(".", 1)[0]
    return f"node-{platform}-{arch}-{version}-{digest}"


def _native_fingerprint(cap: dict) -> dict:
    platform = str(cap.get("platform") or "linux").lower()
    arch = str(cap.get("arch") or "x86_64").lower()
    version = str(cap.get("chrome_version") or "").strip()
    major = version.split(".", 1)[0] if version else "0"
    if platform == "darwin":
        ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
        uad = "macOS"
    elif platform == "windows":
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
        uad = "Windows"
    else:
        ua = (
            f"Mozilla/5.0 (X11; Linux {arch}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
        )
        uad = "Linux"
    return {
        "ua": ua,
        "ua_full_version": version or f"{major}.0.0.0",
        "ua_brand_version": major,
        "platform": uad if uad == "macOS" else (f"{uad} {arch}" if uad == "Linux" else uad),
        "languages": ["zh-CN", "en", "zh", "ja"],
        "cores": 8,
        "memory": 16.0,
        "screen_width": 1920,
        "screen_height": 1080,
        "screen_color_depth": 24,
        "webgl_vendor": "",
        "webgl_renderer": "",
        "webgl_params": {},
        "webgl_viewport_dims": [],
        "uad_platform": uad,
        "uad_platform_version": "",
        "uad_arch": "arm" if "arm" in arch else "x86",
        "uad_model": "",
        "touch_points": 0,
        "timezone": "Asia/Shanghai",
    }


def _ensure_native_profile(server: str, headers: dict, cap: dict) -> str | None:
    profile_id = _native_profile_id(cap)
    try:
        existing = httpx2.get(f"{server}/api/profiles/{profile_id}", headers=headers, timeout=3)
        if existing.status_code == 200:
            return profile_id
        body = {
            "profile_id": profile_id,
            "name": f"Node baseline {cap.get('platform')} {cap.get('chrome_version')}",
            "enabled": True,
            "rollout": {"percent": 100, "nodes": []},
            "fingerprint": _native_fingerprint(cap),
        }
        created = httpx2.post(f"{server}/api/profiles", headers=headers, json=body, timeout=5)
        if created.status_code == 200:
            log.info(f"[BrowserIdentity]已创建节点基线画像: {profile_id}")
            return profile_id
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[BrowserIdentity]确保节点基线画像失败: {exc}")
    return None


_NODE_CACHE: tuple[float, NodeCapabilities] | None = None
_NODE_CACHE_LOCK = Lock()
_NODE_CACHE_TTL = 60.0


def get_node_capabilities() -> NodeCapabilities:
    """读取 Chrome 节点真实能力；不可达时回退本地配置基线."""
    global _NODE_CACHE
    now = time.monotonic()
    with _NODE_CACHE_LOCK:
        if _NODE_CACHE and now - _NODE_CACHE[0] < _NODE_CACHE_TTL:
            return _NODE_CACHE[1]
    config = node_capabilities_from_config(_laboratory())
    server = str(_laboratory().get("chrome_server_host") or "").rstrip("/")
    if not server:
        return config
    headers = {}
    token = get_chrome_api_key()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = httpx2.get(f"{server}/api/capabilities", headers=headers, timeout=3)
        response.raise_for_status()
        payload = (response.json() or {}).get("data") or {}
        native_id = str(payload.get("native_profile_id") or "").strip() or config.native_profile_id
        node = NodeCapabilities(
            platform=normalize_platform(payload.get("platform")),
            native_profile_id=native_id,
            native_user_agent=config.native_user_agent,
            supports_js_simulation=bool(payload.get("supports_js_simulation", True)),
        )
        if node.platform == "unknown":
            node = config
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[BrowserIdentity]读取节点能力失败，回退配置: {exc}")
        node = config
    with _NODE_CACHE_LOCK:
        _NODE_CACHE = (now, node)
    return node


def _bound_from_row(row: dict | None) -> BoundFingerprint | None:
    if not row or not row.get("profile_id"):
        return None
    return BoundFingerprint(
        profile_id=str(row["profile_id"]),
        platform=normalize_platform(row.get("platform")),
        user_id=row.get("user_id"),
    )


def resolve_site_identity(
    site_info: dict | None,
    *,
    user_id: int | None = None,
    repository: BrowserFingerprintRepository | None = None,
) -> BrowserIdentity:
    """解析站点当前请求应使用的有效指纹身份.

    source=native 或缺少用户上下文时不访问数据库，直接使用节点基线。
    """
    policy = FingerprintPolicy.from_site_info(site_info)
    node = get_node_capabilities()

    if policy.source == SOURCE_USER and user_id is not None:
        repo = repository or BrowserFingerprintRepository()
        binding = _bound_from_row(repo.get_active_binding(int(user_id)))
        identity = resolve_identity(policy, node=node, user_id=user_id, user_binding=binding)
    elif policy.source == SOURCE_FIXED:
        repo = repository or BrowserFingerprintRepository()
        fixed = _bound_from_row(repo.get_by_profile_id(policy.profile_id))
        identity = resolve_identity(policy, node=node, fixed_profile=fixed)
    else:
        identity = resolve_identity(policy, node=node, user_id=user_id)

    if identity.mode == MODE_UNSUPPORTED:
        log.warn(
            f"[BrowserIdentity] 指纹策略拒绝使用: source={policy.source} reason={identity.reason} "
            f"node_platform={node.platform}"
        )
    return identity


def resolve_local_site_request_headers(
    site_info: dict | None,
    *,
    user_id: int | None = None,
    site_type: str = "html",
    repository: BrowserFingerprintRepository | None = None,
) -> dict[str, str]:
    """直连 HTTP 只使用本地同步的指纹快照，不依赖 nexus-chrome 节点能力."""
    policy = FingerprintPolicy.from_site_info(site_info)
    repo = repository or BrowserFingerprintRepository()
    binding: dict | None = None
    if policy.source == SOURCE_USER and user_id is not None:
        binding = repo.get_active_binding(int(user_id))
    elif policy.source == SOURCE_FIXED:
        binding = repo.get_by_profile_id(policy.profile_id)
    if not binding:
        return {}
    fingerprint = binding.get("fingerprint") or {}
    if not isinstance(fingerprint, dict) or not fingerprint:
        return {}
    return fingerprint_to_browser_headers(fingerprint, site_type=site_type)


def resolve_site_request_headers(
    site_info: dict | None,
    *,
    user_id: int | None = None,
    site_type: str = "html",
    repository: BrowserFingerprintRepository | None = None,
) -> dict[str, str]:
    """直连 HTTP 使用的生效身份请求头；native 无画像时返回空."""
    identity = resolve_site_identity(site_info, user_id=user_id, repository=repository)
    if not identity.usable or not identity.profile_id:
        return {}
    repo = repository or BrowserFingerprintRepository()
    profile = repo.get_by_profile_id(identity.profile_id)
    if not profile:
        return {}
    fingerprint = profile.get("fingerprint") or {}
    return fingerprint_to_browser_headers(fingerprint, site_type=site_type)
