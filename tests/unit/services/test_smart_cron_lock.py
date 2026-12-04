"""smart cron 必须经过 JobRegistry 的锁包装。"""

from app.services.scheduler.cron_parser import CronParser


class FakeScheduler:
    def __init__(self):
        self.captured = None

    def add_job(self, func=None, *args, **kwargs):
        self.captured = func
        return object()


class FakeRegistry:
    def __init__(self):
        self.calls = []

    def wrap_job(self, func, job_id, dedupe_seconds=0):
        self.calls.append((job_id, dedupe_seconds))
        return ("wrapped", func)


class FakeCore:
    def __init__(self):
        self._scheduler = FakeScheduler()
        self._job_registry = FakeRegistry()


def test_smart_cron_wraps_function():
    core = FakeCore()
    parser = CronParser(core)

    def original() -> None:
        return None

    parser.register_smart_cron("job_x", original, "0 3 * * *")
    assert core._job_registry.calls == [("job_x", 60)]
    assert core._scheduler.captured == ("wrapped", original)
