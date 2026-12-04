"""分布式任务执行器测试。"""

import pytest

from app.infrastructure.distributed_lock import runner
from app.infrastructure.distributed_lock.base import LockAcquisitionError
from app.services.scheduler.job_registry import JobRegistry


class FakeLock:
    def __init__(self, held: bool = False):
        self.held = held
        self.extends = 0
        self.released = False

    def acquire(self) -> bool:
        if self.held:
            return False
        self.held = True
        return True

    def extend(self, seconds: int) -> bool:
        self.extends += 1
        return True

    def release(self) -> None:
        self.held = False
        self.released = True


class FakeManager:
    def __init__(self):
        self.locks: dict[str, FakeLock] = {}

    def create_lock(self, key: str, ttl_seconds: int) -> FakeLock:
        return self.locks.setdefault(key, FakeLock())


@pytest.fixture
def fake_manager(monkeypatch):
    manager = FakeManager()
    monkeypatch.setattr(runner, "get_lock_manager", lambda: manager)
    return manager


def test_run_with_lock_executes_and_releases(fake_manager):
    calls = []
    result = runner.run_with_lock(lambda: calls.append(1) or "ok", "job:a", dedupe_seconds=60)
    assert result == "ok"
    assert calls == [1]
    assert fake_manager.locks["job:a"].released is True


def test_dedupe_window_skips_second_run(fake_manager):
    first = runner.run_with_lock(lambda: 1, "job:a", dedupe_seconds=60)
    second = runner.run_with_lock(lambda: 2, "job:a", dedupe_seconds=60)
    assert first == 1
    assert second is runner.SKIPPED


def test_manual_run_bypasses_dedupe(fake_manager):
    runner.run_with_lock(lambda: 1, "job:a", dedupe_seconds=60)
    with runner.manual_run():
        result = runner.run_with_lock(lambda: 2, "job:a", dedupe_seconds=60)
    assert result == 2


def test_lock_contention_returns_skipped(fake_manager):
    fake_manager.locks["job:a"] = FakeLock(held=True)
    assert runner.run_with_lock(lambda: 1, "job:a") is runner.SKIPPED


def test_lock_contention_can_raise(fake_manager):
    fake_manager.locks["job:a"] = FakeLock(held=True)
    with pytest.raises(LockAcquisitionError):
        runner.run_with_lock(lambda: 1, "job:a", skip_on_locked=False)


def test_interval_dedupe_is_half_period():
    from typing import cast

    from app.services.scheduler.job_registry import TaskConfig

    task = type("T", (), {"trigger": "interval", "hours": 0, "minutes": 5, "seconds": 0})()
    assert JobRegistry._dedupe_seconds(cast(TaskConfig, task)) == 150
    cron = type("T", (), {"trigger": "cron"})()
    assert JobRegistry._dedupe_seconds(cast(TaskConfig, cron)) == 60


def test_leader_election_acquires_single_leader(fake_manager):
    leader_one = runner.SchedulerLeader(lock_manager=fake_manager)
    leader_two = runner.SchedulerLeader(lock_manager=fake_manager)
    assert leader_one.acquire_once() is True
    assert leader_two.acquire_once() is False
    fake_manager.locks["scheduler:leader"].release()
    assert leader_two.acquire_once() is True


def test_non_leader_skips_scheduled_but_allows_manual(fake_manager, monkeypatch):
    class _Leader:
        def is_leader(self):
            return False

    monkeypatch.setattr(runner, "get_scheduler_leader", lambda: _Leader())
    calls = []
    assert runner.run_with_lock(lambda: calls.append("x") or 1, "job:leader") is runner.SKIPPED
    with runner.manual_run():
        assert runner.run_with_lock(lambda: calls.append("m") or 2, "job:leader") == 2
    assert runner.run_with_lock(lambda: calls.append("n") or 3, "job:leader", require_leader=False) == 3
    assert calls == ["m", "n"]
