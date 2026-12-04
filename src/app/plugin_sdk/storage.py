"""插件私有存储：每插件一个 SQLite，只提供连接、迁移和备份."""

import contextlib
import os
import re
import sqlite3
import weakref
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from app.plugin_sdk.settings import settings

# 事务内不可执行的语句，迁移里出现直接拒绝。
_FORBIDDEN_MIGRATION = re.compile(r"\b(VACUUM|PRAGMA\s+journal_mode)\b", re.IGNORECASE)
_ENGINES: weakref.WeakSet[Engine] = weakref.WeakSet()


@dataclass(frozen=True)
class Migration:
    """一条前向迁移；sql 可以是单条或多条语句."""

    version: int
    sql: str | Sequence[str]


class PluginStorage:
    """单个插件的 SQLite 存储，绑定 data/plugins_data/<plugin_id>/storage.sqlite3."""

    def __init__(self, plugin_id: str, data_dir: str | Path):
        self._plugin_id = plugin_id
        self._data_dir = Path(data_dir)
        self._path = self._data_dir / "storage.sqlite3"
        self._engine: Engine | None = None

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def path(self) -> Path:
        return self._path

    def size_bytes(self) -> int:
        total = 0
        for candidate in (self._path, Path(f"{self._path}-wal"), Path(f"{self._path}-shm")):
            try:
                total += candidate.stat().st_size
            except OSError:
                continue
        return total

    def enforce_quota(self, max_bytes: int | None = None) -> None:
        """可选的插件存储配额；NEXUS_PLUGIN_STORAGE_MAX_BYTES 未设置时不限制."""
        limit = max_bytes
        if limit is None:
            raw = os.getenv("NEXUS_PLUGIN_STORAGE_MAX_BYTES", "").strip()
            limit = int(raw) if raw.isdigit() else 0
        if limit > 0 and self.size_bytes() > limit:
            raise RuntimeError(f"插件存储超过配额: {self.size_bytes()} > {limit} bytes")

    def _url(self) -> str:
        template = os.getenv("NEXUS_PLUGIN_STORAGE_URL")
        if template:
            return template.format(plugin_id=self._plugin_id, data_dir=str(self._data_dir))
        return f"sqlite:///{self._path}"

    def _ensure_engine(self) -> Engine:
        if self._engine is None:
            self._init_engine()
        assert self._engine is not None
        return self._engine

    def _init_engine(self) -> None:
        url = self._url()
        if not url.startswith("sqlite"):
            raise NotImplementedError("v1 仅支持 SQLite 存储后端")
        self._data_dir.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, poolclass=NullPool, connect_args={"timeout": 5})

        @event.listens_for(engine, "connect")
        def _set_pragmas(dbapi_connection, _record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

        mode = os.getenv("NEXUS_PLUGIN_STORAGE_JOURNAL", "wal").strip().lower()
        if mode not in {"wal", "delete"}:
            mode = "wal"
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            got = conn.exec_driver_sql(f"PRAGMA journal_mode={mode}").scalar_one()
        if str(got).lower() != mode:
            engine.dispose()
            raise RuntimeError(
                f"journal_mode={got}, expected {mode}; 非本地盘请设置 NEXUS_PLUGIN_STORAGE_JOURNAL=delete"
            )
        _ENGINES.add(engine)
        self._engine = engine

    @contextlib.contextmanager
    def begin(self) -> Iterator[Connection]:
        """打开一个 BEGIN IMMEDIATE 事务，成功提交、异常回滚；读也用它."""
        self.enforce_quota()
        engine = self._ensure_engine()
        conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.exec_driver_sql("ROLLBACK")
                raise
            else:
                conn.exec_driver_sql("COMMIT")
        finally:
            conn.close()

    def migrate(self, migrations: Sequence[Migration]) -> None:
        """按 version 升序执行前向迁移，PRAGMA user_version 记录进度."""
        items = sorted(migrations, key=lambda item: item.version)
        if not items:
            return
        for previous, current in zip(items, items[1:]):
            if current.version <= previous.version:
                raise ValueError("migration version 必须严格递增")
        if any(item.version <= 0 for item in items):
            raise ValueError("migration version 必须为正整数")
        for item in items:
            statements = (item.sql,) if isinstance(item.sql, str) else tuple(item.sql)
            for statement in statements:
                if _FORBIDDEN_MIGRATION.search(statement):
                    raise ValueError("migration 不能包含 VACUUM / PRAGMA journal_mode")
        with self.begin() as conn:
            current = int(conn.exec_driver_sql("PRAGMA user_version").scalar_one())
            if current > items[-1].version:
                raise RuntimeError(f"数据库 schema {current} 高于代码 {items[-1].version}")
            for item in items:
                if item.version <= current:
                    continue
                statements = (item.sql,) if isinstance(item.sql, str) else tuple(item.sql)
                for statement in statements:
                    conn.exec_driver_sql(statement)
                conn.exec_driver_sql(f"PRAGMA user_version={int(item.version)}")

    def backup(self, keep: int = 3) -> Path | None:
        """在线备份到 data/backups/plugins/<id>/，保留最近 keep 份."""
        engine = self._ensure_engine()
        out_dir = Path(settings.data_path) / "backups" / "plugins" / self._plugin_id
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        target = out_dir / f"storage-{stamp}-{uuid4().hex[:6]}.sqlite3"
        tmp = out_dir / f".{target.name}.tmp"
        tmp.unlink(missing_ok=True)
        raw = engine.raw_connection()
        try:
            source = raw.driver_connection
            if source is None:
                raise RuntimeError("无法获取 SQLite 驱动连接")
            destination = sqlite3.connect(tmp)
            try:
                source.backup(destination)
            finally:
                destination.close()
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            raw.close()
        tmp.replace(target)
        self._prune(out_dir, keep)
        return target

    @staticmethod
    def _prune(out_dir: Path, keep: int) -> None:
        if keep <= 0:
            return
        files = sorted(
            out_dir.glob("storage-*.sqlite3"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for stale in files[keep:]:
            with contextlib.suppress(OSError):
                stale.unlink()

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None


def _dispose_engines_after_fork() -> None:
    for engine in list(_ENGINES):
        with contextlib.suppress(Exception):
            engine.dispose(close=False)
    _ENGINES.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_dispose_engines_after_fork)


__all__ = ["Migration", "PluginStorage"]
