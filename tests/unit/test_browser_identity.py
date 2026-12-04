"""浏览器身份策略解析测试（native 默认 / user 绑定 / fixed / 平台不匹配）."""

from unittest.mock import MagicMock, patch

from app.domain.browser_identity import (
    MODE_JS_SIMULATED,
    MODE_NATIVE,
    MODE_UNSUPPORTED,
    BoundFingerprint,
    FingerprintPolicy,
    NodeCapabilities,
    resolve_identity,
)
from app.services.browser_identity_service import resolve_site_identity

_LAB = {"chrome_platform": "linux", "chrome_native_profile_id": ""}


def _node(platform: str = "linux", native_profile_id: str | None = None) -> NodeCapabilities:
    return NodeCapabilities(platform=platform, native_profile_id=native_profile_id)


def test_default_policy_is_native():
    policy = FingerprintPolicy.from_site_info({"chrome": True})
    assert policy.source == "native"
    assert policy.allow_simulated is False
    assert policy.on_incompatible == "fallback_native"


def test_legacy_note_policy_parsed():
    policy = FingerprintPolicy.from_site_info(
        {"note": {"fingerprint_source": "user", "fingerprint_allow_simulated": "true"}}
    )
    assert policy.source == "user"
    assert policy.allow_simulated is True


def test_native_uses_node_baseline_not_user():
    identity = resolve_identity(
        FingerprintPolicy(source="native"),
        node=_node(native_profile_id="node_baseline"),
        user_id=1,
        user_binding=BoundFingerprint("user_1", "linux", 1),
    )
    assert identity.mode == MODE_NATIVE
    assert identity.profile_id == "node_baseline"
    assert identity.resolved_from == "native_baseline"


def test_user_without_context_falls_back_native():
    identity = resolve_identity(FingerprintPolicy(source="user"), node=_node(native_profile_id="node"))
    assert identity.mode == MODE_NATIVE
    assert identity.profile_id == "node"
    assert identity.reason == "no_user_context"


def test_user_binding_missing_falls_back_native():
    identity = resolve_identity(
        FingerprintPolicy(source="user"),
        node=_node(),
        user_id=7,
        user_binding=None,
    )
    assert identity.mode == MODE_NATIVE
    assert identity.resolved_from == "fallback_native"
    assert identity.reason == "user_binding_missing"


def test_user_binding_missing_rejects():
    identity = resolve_identity(
        FingerprintPolicy(source="user", on_incompatible="reject"),
        node=_node(),
        user_id=7,
        user_binding=None,
    )
    assert identity.mode == MODE_UNSUPPORTED
    assert identity.usable is False


def test_user_same_platform_is_native():
    identity = resolve_identity(
        FingerprintPolicy(source="user"),
        node=_node(),
        user_id=7,
        user_binding=BoundFingerprint("user_7", "linux", 7),
    )
    assert identity.mode == MODE_NATIVE
    assert identity.profile_id == "user_7"


def test_user_cross_platform_falls_back_native():
    identity = resolve_identity(
        FingerprintPolicy(source="user"),
        node=_node("linux"),
        user_id=7,
        user_binding=BoundFingerprint("user_7_windows", "windows", 7),
    )
    assert identity.mode == MODE_NATIVE
    assert identity.profile_id is None
    assert identity.reason.startswith("platform_mismatch")


def test_user_cross_platform_allows_simulated():
    identity = resolve_identity(
        FingerprintPolicy(source="user", allow_simulated=True),
        node=_node("linux"),
        user_id=7,
        user_binding=BoundFingerprint("user_7_windows", "windows", 7),
    )
    assert identity.mode == MODE_JS_SIMULATED
    assert identity.profile_id == "user_7_windows"


def test_user_cross_platform_rejects():
    identity = resolve_identity(
        FingerprintPolicy(source="user", on_incompatible="reject"),
        node=_node("linux"),
        user_id=7,
        user_binding=BoundFingerprint("user_7_macos", "macos", 7),
    )
    assert identity.mode == MODE_UNSUPPORTED


def test_fixed_profile_requires_id():
    identity = resolve_identity(FingerprintPolicy(source="fixed"), node=_node(), fixed_profile=None)
    assert identity.mode == MODE_NATIVE
    assert identity.reason == "fixed_profile_missing"


def test_fixed_profile_known_and_matching():
    identity = resolve_identity(
        FingerprintPolicy(source="fixed", profile_id="team_desktop"),
        node=_node(),
        fixed_profile=BoundFingerprint("team_desktop", "linux"),
    )
    assert identity.mode == MODE_NATIVE
    assert identity.profile_id == "team_desktop"
    assert identity.resolved_from == "fixed"


def test_service_native_skips_database():
    """source=native 不读用户绑定（避免使用最后用户画像）."""
    repo = MagicMock()
    with patch("app.services.browser_identity_service.settings") as mock_settings:
        mock_settings.get.return_value = _LAB
        identity = resolve_site_identity({"chrome": True}, user_id=99, repository=repo)
    assert identity.mode == MODE_NATIVE
    repo.get_active_binding.assert_not_called()


def test_service_user_reads_binding():
    repo = MagicMock()
    repo.get_active_binding.return_value = {
        "profile_id": "user_5",
        "platform": "linux",
        "user_id": 5,
    }
    with patch("app.services.browser_identity_service.settings") as mock_settings:
        mock_settings.get.return_value = _LAB
        identity = resolve_site_identity(
            {"chrome": True, "fingerprint_source": "user"},
            user_id=5,
            repository=repo,
        )
    assert identity.mode == MODE_NATIVE
    assert identity.profile_id == "user_5"
    repo.get_active_binding.assert_called_once_with(5)


def test_service_fixed_reads_profile():
    repo = MagicMock()
    repo.get_by_profile_id.return_value = {"profile_id": "fixed_a", "platform": "linux"}
    with patch("app.services.browser_identity_service.settings") as mock_settings:
        mock_settings.get.return_value = _LAB
        identity = resolve_site_identity(
            {"chrome": True, "fingerprint_source": "fixed", "fingerprint_profile_id": "fixed_a"},
            repository=repo,
        )
    assert identity.profile_id == "fixed_a"
    assert identity.resolved_from == "fixed"


def test_site_update_normalizes_fingerprint_policy():
    """站点保存时归一化来源/策略，非 fixed 不保留任意画像 ID."""
    from unittest.mock import MagicMock, patch

    from app.services.site_crud_service import SiteCrudService

    repo = MagicMock()
    repo.get_by_id.return_value = None
    sites = MagicMock()
    engine = MagicMock()
    engine.get_by_name.return_value = MagicMock()
    data = {
        "site_name": "Example",
        "site_note": "{}",
        "fingerprint_source": "user",
        "fingerprint_profile_id": "should_be_dropped",
        "fingerprint_allow_simulated": "yes",
        "fingerprint_on_incompatible": "unknown",
    }
    with patch.object(SiteCrudService, "is_site_duplicate", return_value=False):
        result = SiteCrudService.update_site(
            data=data,
            sites=sites,
            site_entity_repo=repo,
            site_engine=engine,
            site_user_info=MagicMock(),
            indexer_site_config_repo=MagicMock(),
        )
    assert result.code == 0
    note = repo.insert.call_args.args[0].note
    assert note["fingerprint_source"] == "user"
    assert note["fingerprint_profile_id"] == ""
    assert note["fingerprint_allow_simulated"] is True
    assert note["fingerprint_on_incompatible"] == "fallback_native"


def test_site_update_keeps_fixed_profile_id():
    from unittest.mock import MagicMock, patch

    from app.services.site_crud_service import SiteCrudService

    repo = MagicMock()
    repo.get_by_id.return_value = None
    sites = MagicMock()
    engine = MagicMock()
    engine.get_by_name.return_value = MagicMock()
    data = {
        "site_name": "Example",
        "site_note": "{}",
        "fingerprint_source": "fixed",
        "fingerprint_profile_id": " team_desktop ",
    }
    with patch.object(SiteCrudService, "is_site_duplicate", return_value=False):
        result = SiteCrudService.update_site(
            data=data,
            sites=sites,
            site_entity_repo=repo,
            site_engine=engine,
            site_user_info=MagicMock(),
            indexer_site_config_repo=MagicMock(),
        )
    assert result.code == 0
    note = repo.insert.call_args.args[0].note
    assert note["fingerprint_source"] == "fixed"
    assert note["fingerprint_profile_id"] == "team_desktop"


def test_site_partial_update_merges_fingerprint_into_existing_note():
    """只传顶层指纹字段时，保留站点 note 中其他配置。"""
    from unittest.mock import MagicMock, patch

    from app.domain.entities.site import SiteEntity
    from app.services.site_crud_service import SiteCrudService

    existing = SiteEntity(
        id=3,
        name="Example",
        pri=1,
        note={"parse": True, "rate_limit": "5/m", "ua": "keep-me"},
    )
    repo = MagicMock()
    repo.get_by_id.return_value = existing
    sites = MagicMock()
    data = {"site_id": "3", "site_name": "Example", "fingerprint_source": "user"}
    with patch.object(SiteCrudService, "is_site_duplicate", return_value=False):
        result = SiteCrudService.update_site(
            data=data,
            sites=sites,
            site_entity_repo=repo,
            site_engine=MagicMock(),
            site_user_info=MagicMock(),
            indexer_site_config_repo=MagicMock(),
        )
    assert result.code == 0
    updated_note = repo.update.call_args.args[0].note
    assert updated_note["fingerprint_source"] == "user"
    assert updated_note["parse"] is True
    assert updated_note["rate_limit"] == "5/m"
    assert updated_note["ua"] == "keep-me"
