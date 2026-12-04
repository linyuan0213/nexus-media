"""分布式任务执行：互斥锁、续租与近期去重."""

import contextlib
import contextvars
import threading
from collections.abc import Callable, Iterator
from typing import Any

import log
from app.infrastructure.distributed_lock.base import LockAcquisitionError
from app.infrastructure.distributed_lock.lock_manager import get_lock_manager


class _Skipped:
    """锁被占用或处于去重窗口时的返回值."""

    def __repr__(self) -> str:
        return "<SKIPPED>"


SKIPPED = _Skipped()
_MANUAL_RUN = contextvars.ContextVar("distributed_lock_manual_run", default=False)


@contextlib.contextmanager
def manual_run() -> Iterator[None]:
    """手动执行期间跳过“近期去重”标记；互斥锁仍然生效."""
    token = _MANUAL_RUN.set(True)
    try:
        yield
    finally:
        _MANUAL_RUN.reset(token)


class SchedulerLeader:
    """调度器选主：只有 leader 执行定时任务，避免多实例各自调度导致重复执行."""

    def __init__(self, ttl_seconds: int = 30, lock_manager=None):
        self._ttl_seconds = max(10, int(ttl_seconds))
        self._manager = lock_manager
        self._mu = threading.Lock()
        self._lock = None
        self._leader = False
        self._started = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _manager_get(self):
        return self._manager or get_lock_manager()

    def start(self) -> None:
        with self._mu:
            if self._started:
                return
            self._started = True
        self.acquire_once()
        self._thread = threading.Thread(target=self._run, name="scheduler-leader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._mu:
            if not self._started:
                return
            self._started = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        with self._mu:
            lock = self._lock if self._leader else None
            self._leader = False
            self._lock = None
        if lock is not None:
            with contextlib.suppress(Exception):
                lock.release()

    def acquire_once(self) -> bool:
        lock = self._manager_get().create_lock("scheduler:leader", self._ttl_seconds)
        acquired = lock.acquire()
        with self._mu:
            self._lock = lock if acquired else None
            self._leader = acquired
        if acquired:
            log.info("[Scheduler]当前实例成为调度 leader")
        return acquired

    def is_leader(self) -> bool:
        with self._mu:
            if not self._started:
                # 未启用选主（脚本/单测直接调用）时保持旧行为
                return True
            return self._leader

    def _run(self) -> None:
        interval = max(5, self._ttl_seconds // 3)
        while not self._stop_event.wait(interval):
            with self._mu:
                lock = self._lock
                leader = self._leader
            if leader and lock is not None:
                try:
                    renewed = lock.extend(self._ttl_seconds)
                except Exception as exc:  # noqa: BLE001
                    log.warn(f"[Scheduler]leader 锁续租失败: {exc}")
                    renewed = False
                if renewed:
                    continue
                with self._mu:
                    self._leader = False
                    self._lock = None
                log.warn("[Scheduler]leader 锁丢失，尝试重新选主")
            self.acquire_once()


_LEADER: SchedulerLeader | None = None


def get_scheduler_leader() -> SchedulerLeader:
    global _LEADER
    if _LEADER is None:
        _LEADER = SchedulerLeader()
    return _LEADER


def run_with_lock(
    func: Callable[[], Any],
    lock_key: str,
    ttl_seconds: int = 300,
    *,
    dedupe_seconds: int = 0,
    skip_on_locked: bool = True,
    require_leader: bool = True,
) -> Any:
    """在分布式锁内执行；可选 dedupe 窗口防止多实例顺序重复执行.

    dedupe 标记不主动释放，只在运行期间续租，结束后再续一个窗口；
    这样多实例各自的调度时间漂移不会造成同一轮任务执行两次。
    """
    if require_leader and not _MANUAL_RUN.get() and not get_scheduler_leader().is_leader():
        log.debug(f"[Lock] {lock_key} 非调度 leader，跳过执行")
        return SKIPPED
    manager = get_lock_manager()
    marker = None
    if dedupe_seconds > 0 and not _MANUAL_RUN.get():
        marker = manager.create_lock(f"{lock_key}:recent", dedupe_seconds)
        if not marker.acquire():
            log.info(f"[Lock] {lock_key} 处于去重窗口内，跳过执行")
            return SKIPPED

    lock = manager.create_lock(lock_key, ttl_seconds)
    if not lock.acquire():
        if skip_on_locked:
            log.info(f"[Lock] {lock_key} 已被占用，跳过执行")
            return SKIPPED
        raise LockAcquisitionError(f"无法获取锁: {lock_key}")

    stop_event = threading.Event()

    def _renew() -> None:
        interval = max(10, ttl_seconds // 3)
        while not stop_event.wait(interval):
            try:
                lock.extend(ttl_seconds)
            except Exception as exc:  # noqa: BLE001 - 续租失败只记录，锁仍会按 TTL 过期
                log.warn(f"[Lock] {lock_key} 续租失败: {exc}")
            if marker is not None:
                with contextlib.suppress(Exception):
                    marker.extend(dedupe_seconds)

    renewer = threading.Thread(target=_renew, name=f"lock-renew-{lock_key[-24:]}", daemon=True)
    renewer.start()
    try:
        return func()
    finally:
        stop_event.set()
        if marker is not None:
            with contextlib.suppress(Exception):
                marker.extend(dedupe_seconds)
        with contextlib.suppress(Exception):
            lock.release()


__all__ = [
    "SKIPPED",
    "SchedulerLeader",
    "get_scheduler_leader",
    "manual_run",
    "run_with_lock",
]
