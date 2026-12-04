"""浏览器指纹画像快照与用户绑定模型.

避免把用户真实指纹写入全局默认配置：每个用户各自绑定一条画像，
站点按策略选择使用节点基线或用户画像。
"""

from sqlalchemy import Integer, Sequence, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base


class BROWSERFPUSERPROFILE(Base):
    """用户指纹画像快照（一个用户可保留桌面/移动多条，ACTIVE 标记当前绑定）."""

    __tablename__ = "BROWSER_FP_USER_PROFILE"
    __table_args__ = (UniqueConstraint("PROFILE_ID", name="UN_BROWSER_FP_PROFILE_ID"),)

    ID: Mapped[int] = mapped_column(Integer, Sequence("ID"), primary_key=True)
    USER_ID: Mapped[int] = mapped_column(Integer, index=True)
    PROFILE_ID: Mapped[str] = mapped_column(String(128))
    PLATFORM: Mapped[str] = mapped_column(String(32), default="", server_default="")
    FINGERPRINT: Mapped[str] = mapped_column(Text, default="")
    ACTIVE: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    CREATED_AT: Mapped[str] = mapped_column(String(32), default="", server_default="")
    UPDATED_AT: Mapped[str] = mapped_column(String(32), default="", server_default="")
