"""浏览器指纹画像仓储：用户绑定与固定画像快照."""

from datetime import datetime
from typing import Any

from app.db.models.browser_fingerprint import BROWSERFPUSERPROFILE
from app.db.repositories.base_repository import BaseRepository
from app.utils.json_utils import JsonUtils


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _row_to_dict(row: BROWSERFPUSERPROFILE) -> dict[str, Any]:
    try:
        fingerprint = JsonUtils.loads(row.FINGERPRINT or "{}")
    except TypeError, ValueError:
        fingerprint = {}
    return {
        "user_id": int(row.USER_ID),
        "profile_id": str(row.PROFILE_ID),
        "platform": str(row.PLATFORM or ""),
        "fingerprint": fingerprint if isinstance(fingerprint, dict) else {},
        "active": bool(row.ACTIVE),
        "updated_at": str(row.UPDATED_AT or ""),
    }


class BrowserFingerprintRepository(BaseRepository):
    """用户指纹画像绑定读写."""

    def get_active_binding(self, user_id: int) -> dict[str, Any] | None:
        """返回用户当前生效的画像绑定（无则 None）."""
        if not user_id:
            return None
        with self.readonly() as db:
            row = (
                db.query(BROWSERFPUSERPROFILE)
                .filter(
                    BROWSERFPUSERPROFILE.USER_ID == int(user_id),
                    BROWSERFPUSERPROFILE.ACTIVE == 1,
                )
                .order_by(BROWSERFPUSERPROFILE.UPDATED_AT.desc())
                .first()
            )
            return _row_to_dict(row) if row else None

    def get_by_profile_id(self, profile_id: str) -> dict[str, Any] | None:
        """按画像 ID 查询快照（固定画像校验用）."""
        if not profile_id:
            return None
        with self.readonly() as db:
            row = db.query(BROWSERFPUSERPROFILE).filter(BROWSERFPUSERPROFILE.PROFILE_ID == profile_id).first()
            return _row_to_dict(row) if row else None

    def list_user_profiles(self, user_id: int) -> list[dict[str, Any]]:
        with self.readonly() as db:
            rows = (
                db.query(BROWSERFPUSERPROFILE)
                .filter(BROWSERFPUSERPROFILE.USER_ID == int(user_id))
                .order_by(BROWSERFPUSERPROFILE.UPDATED_AT.desc())
                .all()
            )
            return [_row_to_dict(row) for row in rows]

    def has_active_desktop_binding(self, user_id: int) -> bool:
        """用户是否已有生效的桌面端绑定（移动端提交不覆盖桌面端）."""
        binding = self.get_active_binding(user_id)
        if not binding:
            return False
        return str(binding.get("platform") or "") in ("linux", "macos", "windows")

    def upsert_profile(
        self,
        *,
        user_id: int,
        profile_id: str,
        platform: str,
        fingerprint: dict,
        active: bool,
    ) -> dict[str, Any]:
        """写入/更新画像快照；active=True 时原子切换该用户的生效绑定."""
        now = _now()
        payload = JsonUtils.dumps(fingerprint or {})
        with self.session() as db:
            row = db.query(BROWSERFPUSERPROFILE).filter(BROWSERFPUSERPROFILE.PROFILE_ID == str(profile_id)).first()
            if row is None:
                row = BROWSERFPUSERPROFILE(
                    USER_ID=int(user_id),
                    PROFILE_ID=str(profile_id),
                    PLATFORM=str(platform or ""),
                    FINGERPRINT=payload,
                    ACTIVE=0,
                    CREATED_AT=now,
                    UPDATED_AT=now,
                )
                db.add(row)
            else:
                row.USER_ID = int(user_id)
                row.PLATFORM = str(platform or "")
                row.FINGERPRINT = payload
                row.UPDATED_AT = now
            if active:
                db.query(BROWSERFPUSERPROFILE).filter(
                    BROWSERFPUSERPROFILE.USER_ID == int(user_id),
                    BROWSERFPUSERPROFILE.PROFILE_ID != str(profile_id),
                ).update({BROWSERFPUSERPROFILE.ACTIVE: 0}, synchronize_session=False)
            row.ACTIVE = 1 if active else 0
            db.flush()
            return _row_to_dict(row)

    def deactivate_user(self, user_id: int) -> None:
        with self.session() as db:
            db.query(BROWSERFPUSERPROFILE).filter(BROWSERFPUSERPROFILE.USER_ID == int(user_id)).update(
                {BROWSERFPUSERPROFILE.ACTIVE: 0}, synchronize_session=False
            )
