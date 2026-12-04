"""存储后端存在性检查测试."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.storage import backend_resolver


def test_local_exists(tmp_path):
    path = tmp_path / "a.mkv"
    path.write_text("x", encoding="utf-8")
    assert backend_resolver.storage_path_exists(str(path)) is True
    assert backend_resolver.storage_path_exists(str(tmp_path / "missing.mkv")) is False


def test_remote_uses_backend_exists(monkeypatch):
    backend = MagicMock()
    backend.exists.return_value = True
    monkeypatch.setattr(backend_resolver, "resolve_storage_backend", lambda _backend_id: backend)

    assert backend_resolver.storage_path_exists("/remote/a.mkv", SimpleNamespace(id=7)) is True
    backend.exists.assert_called_once_with("/remote/a.mkv")


def test_unresolved_remote_is_missing(monkeypatch):
    monkeypatch.setattr(backend_resolver, "resolve_storage_backend", lambda _backend_id: None)
    assert backend_resolver.storage_path_exists("/remote/a.mkv", 999) is False
