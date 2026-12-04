"""backfill transfer ledger from legacy tables

Revision ID: ed3fbc920633
Revises: 527999ba1d8a
Create Date: 2026-11-23 20:13:26.205715

把 TRANSFER_HISTORY / SYNC_HISTORY / TRANSFER_BLACKLIST 回填到
TRANSFER_LEDGER 与 TRANSFER_EVENT，并补齐账本展示字段。
迁移执行前会校验回填完整性；不删除旧表（由后续迁移负责）。
"""

from __future__ import annotations

import hashlib
import os
import re

import sqlalchemy as sa

from alembic import op

revision = "ed3fbc920633"
down_revision = "527999ba1d8a"
branch_labels = None
depends_on = None

_SEASON_EPISODE_RE = re.compile(r"(?i)S(\d+)(?:\s*E(\d+)(?:\s*[-~]\s*E?(\d+))?)?")

_NEW_COLUMNS = {
    "KIND": sa.Column("KIND", sa.String(length=8), nullable=False, server_default="file"),
    "SOURCE": sa.Column("SOURCE", sa.String(length=255), nullable=False, server_default=""),
    "CATEGORY": sa.Column("CATEGORY", sa.String(length=255), nullable=False, server_default=""),
    "POSTER": sa.Column("POSTER", sa.String(length=1024), nullable=True),
    "FILES_CHECKED_AT": sa.Column("FILES_CHECKED_AT", sa.String(length=20), nullable=True),
    "SERIES_KEY": sa.Column("SERIES_KEY", sa.String(length=64), nullable=True),
}


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(str(part or "") for part in parts).encode("utf-8")).hexdigest()


def _norm(path: str | None) -> str:
    return os.path.normpath(str(path or ""))


def _placement(
    source_backend: str,
    source_path: str,
    source_filename: str,
    dest_backend: str,
    dest_path: str,
    dest_filename: str,
):
    src = _hash(source_backend or "local", _norm(source_path), source_filename or "")
    dst = _hash(dest_backend or "local", _norm(dest_path), dest_filename or "")
    return src, dst, _hash(src, dst)


def _inspect(bind):
    return sa.inspect(bind)


def _has_table(bind, name: str) -> bool:
    return name in _inspect(bind).get_table_names()


def _has_column(bind, table: str, column: str) -> bool:
    if not _has_table(bind, table):
        return False
    return column in {item["name"] for item in _inspect(bind).get_columns(table)}


def _reflect(bind, name: str) -> sa.Table:
    return sa.Table(name, sa.MetaData(), autoload_with=bind)


def _parse_season_episode(value: object) -> tuple[int | None, int | None, int | None]:
    text = str(value or "")
    if not text:
        return None, None, None
    match = _SEASON_EPISODE_RE.search(text)
    if not match:
        return None, None, None
    season = int(match.group(1))
    episode = int(match.group(2)) if match.group(2) else None
    episode_end = int(match.group(3)) if match.group(3) else episode
    return season, episode, episode_end


def _add_columns(bind) -> None:
    if not _has_table(bind, "TRANSFER_LEDGER"):
        return
    for name, column in _NEW_COLUMNS.items():
        if not _has_column(bind, "TRANSFER_LEDGER", name):
            op.add_column("TRANSFER_LEDGER", column)


def _upsert_ledger(bind, ledger: sa.Table, values: dict) -> tuple[int, str]:
    row = bind.execute(sa.select(ledger.c.ID).where(ledger.c.LEDGER_KEY == values["LEDGER_KEY"])).first()
    if row is not None:
        update_values = {k: v for k, v in values.items() if k not in {"LEDGER_KEY", "FIRST_AT", "PLACEMENT_COUNT"}}
        bind.execute(ledger.update().where(ledger.c.ID == row[0]).values(**update_values))
        return int(row[0]), "update"
    result = bind.execute(ledger.insert().values(**values))
    return int(result.inserted_primary_key[0]), "insert"


def _insert_event(
    bind,
    event: sa.Table,
    ledger_id: int,
    ledger_key: str,
    event_type: str,
    at: str,
    values: dict,
) -> bool:
    event_key = _hash(ledger_key, event_type, at)
    exists = bind.execute(sa.select(event.c.ID).where(event.c.EVENT_KEY == event_key)).first()
    if exists is not None:
        return False
    payload = {
        "EVENT_KEY": event_key,
        "LEDGER_ID": ledger_id,
        "LEDGER_KEY": ledger_key,
        "EVENT_TYPE": event_type,
        "STATUS": "succeeded",
        "ORIGIN": values.get("ORIGIN", ""),
        "MODE": values.get("MODE", ""),
        "ROLE": values.get("ROLE", "primary"),
        "KIND": values.get("KIND", "file"),
        "SOURCE_KEY": values.get("SOURCE_KEY", ""),
        "SOURCE_BACKEND": values.get("SOURCE_BACKEND", "local"),
        "SOURCE_PATH": values.get("SOURCE_PATH", ""),
        "SOURCE_FILENAME": values.get("SOURCE_FILENAME", ""),
        "DEST_KEY": values.get("DEST_KEY", ""),
        "DEST_BACKEND": values.get("DEST_BACKEND", "local"),
        "DEST_PATH": values.get("DEST_PATH", ""),
        "DEST_FILENAME": values.get("DEST_FILENAME", ""),
        "IDENTITY_ID": values.get("IDENTITY_ID"),
        "MEDIA_TYPE": values.get("MEDIA_TYPE", ""),
        "SEASON_NUMBER": values.get("SEASON_NUMBER"),
        "EPISODE_NUMBER": values.get("EPISODE_NUMBER"),
        "EPISODE_END": values.get("EPISODE_END"),
        "OCCURRED_AT": at,
        "CREATED_AT": at,
    }
    bind.execute(event.insert().values(**payload))
    return True


def _history_values(row) -> dict:
    season, episode, episode_end = row.SEASON_NUMBER, row.EPISODE_NUMBER, row.EPISODE_END
    if season is None and episode is None:
        season, episode, episode_end = _parse_season_episode(getattr(row, "SEASON_EPISODE", ""))
    src_key, dst_key, key = _placement(
        "local",
        row.SOURCE_PATH,
        row.SOURCE_FILENAME,
        row.DST_BACKEND or "local",
        row.DEST_PATH,
        row.DEST_FILENAME,
    )
    return {
        "LEDGER_KEY": key,
        "SOURCE_KEY": src_key,
        "DEST_KEY": dst_key,
        "SOURCE_PATH": _norm(row.SOURCE_PATH),
        "SOURCE_FILENAME": row.SOURCE_FILENAME or "",
        "SOURCE_BACKEND": "local",
        "DEST_PATH": _norm(row.DEST_PATH),
        "DEST_FILENAME": row.DEST_FILENAME or "",
        "DEST_BACKEND": row.DST_BACKEND or "local",
        "ORIGIN": "transfer",
        "MODE": row.MODE or "",
        "ROLE": "primary",
        "KIND": "file",
        "SOURCE": row.SOURCE or "",
        "CATEGORY": row.CATEGORY or "",
        "POSTER": row.POSTER,
        "MEDIA_TYPE": row.TYPE or "",
        "TITLE": row.TITLE or "",
        "YEAR": row.YEAR or "",
        "TMDBID": int(row.TMDBID or 0),
        "IDENTITY_ID": row.IDENTITY_ID,
        "SERIES_KEY": row.SERIES_KEY,
        "ANCHOR_PROVIDER": row.ANCHOR_PROVIDER,
        "ANCHOR_EXTERNAL_ID": row.ANCHOR_EXTERNAL_ID,
        "CONTENT_PROFILE": row.CONTENT_PROFILE,
        "SEASON_NUMBER": season,
        "EPISODE_NUMBER": episode,
        "EPISODE_END": episode_end,
        "SOURCE_STATE": row.SOURCE_STATE,
        "SOURCE_DELETED_AT": row.SOURCE_DELETED_AT,
        "DEST_STATE": row.DEST_STATE,
        "DEST_DELETED_AT": row.DEST_DELETED_AT,
        "FILES_CHECKED_AT": row.FILES_CHECKED_AT,
        "FIRST_AT": row.DATE or "",
        "LAST_AT": row.DATE or "",
        "REPAIR_COUNT": 0,
        "PLACEMENT_COUNT": 1,
    }


def _sync_values(row) -> dict:
    path = _norm(row.PATH)
    src = _norm(row.SRC)
    dest_root = _norm(row.DEST)
    try:
        rel = os.path.relpath(path, src)
        dest_full = dest_root if rel == "." else _norm(os.path.join(dest_root, rel))
    except ValueError:
        dest_full = dest_root
    dest_path = os.path.dirname(dest_full)
    dest_filename = os.path.basename(dest_full)
    src_key, dst_key, key = _placement(
        "local", os.path.dirname(path), os.path.basename(path), "local", dest_path, dest_filename
    )
    return {
        "LEDGER_KEY": key,
        "SOURCE_KEY": src_key,
        "DEST_KEY": dst_key,
        "SOURCE_PATH": os.path.dirname(path),
        "SOURCE_FILENAME": os.path.basename(path),
        "SOURCE_BACKEND": "local",
        "DEST_PATH": dest_path,
        "DEST_FILENAME": dest_filename,
        "DEST_BACKEND": "local",
        "ORIGIN": "directory_sync",
        "MODE": "",
        "ROLE": "primary",
        "KIND": "dir" if not os.path.splitext(dest_filename)[1] else "file",
        "SOURCE": "目录同步",
        "CATEGORY": "",
        "POSTER": None,
        "MEDIA_TYPE": "",
        "TITLE": "",
        "YEAR": "",
        "TMDBID": 0,
        "IDENTITY_ID": None,
        "ANCHOR_PROVIDER": None,
        "ANCHOR_EXTERNAL_ID": None,
        "CONTENT_PROFILE": None,
        "SEASON_NUMBER": None,
        "EPISODE_NUMBER": None,
        "EPISODE_END": None,
        "SOURCE_STATE": "present",
        "SOURCE_DELETED_AT": None,
        "DEST_STATE": "present",
        "DEST_DELETED_AT": None,
        "FILES_CHECKED_AT": None,
        "FIRST_AT": "",
        "LAST_AT": "",
        "REPAIR_COUNT": 0,
        "PLACEMENT_COUNT": 1,
    }


def _blacklist_values(path: str) -> dict:
    full = _norm(path)
    src_key, dst_key, key = _placement("local", os.path.dirname(full), os.path.basename(full), "blacklist", "", "")
    return {
        "LEDGER_KEY": key,
        "SOURCE_KEY": src_key,
        "DEST_KEY": dst_key,
        "SOURCE_PATH": os.path.dirname(full),
        "SOURCE_FILENAME": os.path.basename(full),
        "SOURCE_BACKEND": "local",
        "DEST_PATH": "",
        "DEST_FILENAME": "",
        "DEST_BACKEND": "local",
        "ORIGIN": "blacklist",
        "MODE": "",
        "ROLE": "primary",
        "KIND": "dir" if not os.path.splitext(os.path.basename(full))[1] else "file",
        "SOURCE": "",
        "CATEGORY": "",
        "POSTER": None,
        "MEDIA_TYPE": "",
        "TITLE": "",
        "YEAR": "",
        "TMDBID": 0,
        "IDENTITY_ID": None,
        "ANCHOR_PROVIDER": None,
        "ANCHOR_EXTERNAL_ID": None,
        "CONTENT_PROFILE": None,
        "SEASON_NUMBER": None,
        "EPISODE_NUMBER": None,
        "EPISODE_END": None,
        "SOURCE_STATE": "present",
        "SOURCE_DELETED_AT": None,
        "DEST_STATE": "unknown",
        "DEST_DELETED_AT": None,
        "FILES_CHECKED_AT": None,
        "FIRST_AT": "",
        "LAST_AT": "",
        "REPAIR_COUNT": 0,
        "PLACEMENT_COUNT": 1,
    }


def upgrade() -> None:
    bind = op.get_bind()
    _add_columns(bind)
    if not _has_table(bind, "TRANSFER_LEDGER"):
        raise RuntimeError("TRANSFER_LEDGER 不存在，无法回填")

    ledger = _reflect(bind, "TRANSFER_LEDGER")
    event = _reflect(bind, "TRANSFER_EVENT") if _has_table(bind, "TRANSFER_EVENT") else None

    expected_history: set[str] = set()
    expected_sync: set[str] = set()
    expected_blacklist: set[str] = set()

    if _has_table(bind, "TRANSFER_HISTORY"):
        history = _reflect(bind, "TRANSFER_HISTORY")
        for row in bind.execute(sa.select(history)).all():
            values = _history_values(row)
            expected_history.add(values["LEDGER_KEY"])
            ledger_id, _action = _upsert_ledger(bind, ledger, values)
            if event is not None:
                _insert_event(
                    bind,
                    event,
                    ledger_id,
                    values["LEDGER_KEY"],
                    "transfer.completed",
                    values["LAST_AT"],
                    values,
                )

    if _has_table(bind, "SYNC_HISTORY"):
        sync = _reflect(bind, "SYNC_HISTORY")
        for row in bind.execute(sa.select(sync)).all():
            values = _sync_values(row)
            expected_sync.add(values["LEDGER_KEY"])
            ledger_id, _action = _upsert_ledger(bind, ledger, values)
            if event is not None:
                _insert_event(bind, event, ledger_id, values["LEDGER_KEY"], "sync.completed", "", values)

    if _has_table(bind, "TRANSFER_BLACKLIST"):
        blacklist = _reflect(bind, "TRANSFER_BLACKLIST")
        for row in bind.execute(sa.select(blacklist)).all():
            values = _blacklist_values(row.PATH)
            expected_blacklist.add(values["LEDGER_KEY"])
            _upsert_ledger(bind, ledger, values)

    # 完整性校验：任何旧记录键必须存在于对应账本来源。
    checks = (
        ("transfer", expected_history),
        ("directory_sync", expected_sync),
        ("blacklist", expected_blacklist),
    )
    for origin, expected in checks:
        if not expected:
            continue
        actual = {
            str(item[0]) for item in bind.execute(sa.select(ledger.c.LEDGER_KEY).where(ledger.c.ORIGIN == origin)).all()
        }
        missing = expected - actual
        if missing:
            raise RuntimeError(f"{origin} 账本回填缺失 {len(missing)} 条，示例: {sorted(missing)[:3]}")


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "TRANSFER_LEDGER"):
        return
    with op.batch_alter_table("TRANSFER_LEDGER") as batch:
        for name in reversed(list(_NEW_COLUMNS)):
            if _has_column(bind, "TRANSFER_LEDGER", name):
                batch.drop_column(name)
