"""搜索排队超时不能被当作站点限流退避。"""

import threading

from app.sites.search.search_gate import SiteSearchBusyError, SiteSearchGate


def test_queue_timeout_does_not_defer_site():
    gate = SiteSearchGate(lock_manager=object())
    lock = threading.BoundedSemaphore(1)
    lock.acquire()
    gate._local_locks["site-a"] = lock
    try:
        try:
            with gate.acquire("site-a", timeout=0.05):
                pass
        except SiteSearchBusyError:
            pass
        else:
            raise AssertionError("expected busy")
    finally:
        lock.release()
    assert not gate._deferred_until
