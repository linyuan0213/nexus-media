"""存储后端解析与存在性检查的公共入口."""

from __future__ import annotations

import os
from typing import Any

from app.db.repositories.storage_backend_repo_adapter import StorageBackendRepositoryAdapter
from app.storage.backends.base import StorageBackend, StorageConfig, StorageType
from app.storage.config_models import LocalStorageConfig
from app.storage.factory import StorageBackendFactory


def resolve_storage_backend(backend_id: Any) -> StorageBackend | None:
    """按后端 ID 创建存储后端；local 或空值返回 None."""
    value = str(backend_id or "").strip()
    if not value or value == "local":
        return None
    try:
        entity = StorageBackendRepositoryAdapter().get_by_id(int(value))
        if not entity:
            return None
        info = StorageBackendFactory.get_config_info(entity.type)
        stype, cls = info if info else (StorageType.LOCAL, LocalStorageConfig)
        config: StorageConfig = cls(id=str(entity.id), name=entity.name, type=stype, enabled=entity.enabled)
        for key, item in (entity.config or {}).items():
            if hasattr(config, key):
                setattr(config, key, item)
        return StorageBackendFactory.create(config)
    except Exception:  # noqa: BLE001 - 解析失败由调用方按不存在处理
        return None


def storage_path_exists(path: str, backend_id: Any = "local") -> bool:
    """backend 感知的路径存在性检查，避免远程目标被本地 os.path.exists 误判."""
    if not path:
        return False
    backend_key = str(backend_id or "").strip()
    if backend_key and backend_key != "local":
        backend = resolve_storage_backend(backend_key)
        if backend is None:
            return False
        try:
            return bool(backend.exists(path))
        except Exception:  # noqa: BLE001
            return False
    return os.path.exists(os.path.normpath(path))
