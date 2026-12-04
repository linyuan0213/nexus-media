"""站点搜索执行超时：排队锁只限制并发，请求本身也必须有硬上限."""

from app.core.settings import settings


def site_request_timeout() -> float:
    subscribe = settings.get("subscribe") or {}
    try:
        return max(10.0, float(subscribe.get("site_request_timeout", 45) or 45))
    except TypeError, ValueError:
        return 45.0
