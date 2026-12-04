"""迁移期对账：旧表 -> 账本/事件计数一致，删除后引用完整."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import create_engine

from app.db.models import Base

_ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _create_legacy(bind) -> None:
    meta = sa.MetaData()
    sa.Table(
        "TRANSFER_HISTORY",
        meta,
        sa.Column("ID", sa.Integer(), primary_key=True),
        sa.Column("MODE", sa.String(255)),
        sa.Column("TYPE", sa.String(255)),
        sa.Column("CATEGORY", sa.String(255)),
        sa.Column("TMDBID", sa.Integer()),
        sa.Column("TITLE", sa.String(255)),
        sa.Column("YEAR", sa.String(255)),
        sa.Column("SEASON_EPISODE", sa.String(255)),
        sa.Column("SEASON_NUMBER", sa.Integer()),
        sa.Column("EPISODE_NUMBER", sa.Integer()),
        sa.Column("EPISODE_END", sa.Integer()),
        sa.Column("SOURCE", sa.String(255)),
        sa.Column("SOURCE_PATH", sa.String(512)),
        sa.Column("SOURCE_FILENAME", sa.String(255)),
        sa.Column("DEST_PATH", sa.String(255)),
        sa.Column("DEST_FILENAME", sa.String(255)),
        sa.Column("POSTER", sa.String(1024)),
        sa.Column("DST_BACKEND", sa.String(64)),
        sa.Column("DATE", sa.String(20)),
        sa.Column("IDENTITY_ID", sa.String(26)),
        sa.Column("SERIES_KEY", sa.String(64)),
        sa.Column("ANCHOR_PROVIDER", sa.String(64)),
        sa.Column("ANCHOR_EXTERNAL_ID", sa.String(255)),
        sa.Column("CONTENT_PROFILE", sa.String(64)),
        sa.Column("SOURCE_STATE", sa.String(16)),
        sa.Column("SOURCE_DELETED_AT", sa.String(20)),
        sa.Column("DEST_STATE", sa.String(16)),
        sa.Column("DEST_DELETED_AT", sa.String(20)),
        sa.Column("FILES_CHECKED_AT", sa.String(20)),
    )
    sa.Table(
        "TRANSFER_BLACKLIST",
        meta,
        sa.Column("ID", sa.Integer(), primary_key=True),
        sa.Column("PATH", sa.String(512)),
    )
    sa.Table(
        "SYNC_HISTORY",
        meta,
        sa.Column("ID", sa.Integer(), primary_key=True),
        sa.Column("SYNC_KEY", sa.String(64)),
        sa.Column("PATH", sa.String(512)),
        sa.Column("SRC", sa.String(255)),
        sa.Column("DEST", sa.String(255)),
    )
    meta.create_all(bind)


def _seed_legacy(bind) -> None:
    history = sa.Table("TRANSFER_HISTORY", sa.MetaData(), autoload_with=bind)
    bind.execute(
        history.insert().values(
            MODE="link",
            TYPE="tv",
            CATEGORY="tv",
            TMDBID=1,
            TITLE="Show",
            YEAR="2024",
            SEASON_EPISODE="S01 E02",
            SEASON_NUMBER=1,
            EPISODE_NUMBER=2,
            EPISODE_END=2,
            SOURCE="手动",
            SOURCE_PATH="/src/Show",
            SOURCE_FILENAME="E02.mkv",
            DEST_PATH="/lib/Show/Season 1",
            DEST_FILENAME="E02.mkv",
            POSTER="p.jpg",
            DST_BACKEND="local",
            DATE="2024-01-02 10:00:00",
            IDENTITY_ID="id-1",
        )
    )
    bind.execute(
        sa.Table("TRANSFER_BLACKLIST", sa.MetaData(), autoload_with=bind).insert().values(PATH="/src/Show/E02.mkv")
    )
    bind.execute(
        sa.Table("SYNC_HISTORY", sa.MetaData(), autoload_with=bind)
        .insert()
        .values(SYNC_KEY="k1", PATH="/sync/Show/E01.mkv", SRC="/sync", DEST="/lib")
    )


def _backfill(bind, migration) -> None:
    ledger = migration._reflect(bind, "TRANSFER_LEDGER")
    event = migration._reflect(bind, "TRANSFER_EVENT")
    history = migration._reflect(bind, "TRANSFER_HISTORY")
    for row in bind.execute(sa.select(history)).all():
        values = migration._history_values(row)
        ledger_id, _ = migration._upsert_ledger(bind, ledger, values)
        migration._insert_event(
            bind,
            event,
            ledger_id,
            values["LEDGER_KEY"],
            "transfer.completed",
            values["LAST_AT"],
            values,
        )
    sync = migration._reflect(bind, "SYNC_HISTORY")
    for row in bind.execute(sa.select(sync)).all():
        values = migration._sync_values(row)
        ledger_id, _ = migration._upsert_ledger(bind, ledger, values)
        migration._insert_event(bind, event, ledger_id, values["LEDGER_KEY"], "sync.completed", "", values)
    blacklist = migration._reflect(bind, "TRANSFER_BLACKLIST")
    for row in bind.execute(sa.select(blacklist)).all():
        migration._upsert_ledger(bind, ledger, migration._blacklist_values(row.PATH))


def test_reconcile_pre_and_post_drop(capsys):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    migration = _load(
        "_transfer_ledger_backfill",
        "alembic/versions/ed3fbc920633_backfill_transfer_ledger_from_legacy_.py",
    )
    reconcile = _load("_transfer_ledger_reconcile", "scripts/reconcile_transfer_ledger.py")

    with engine.begin() as bind:
        _create_legacy(bind)
        _seed_legacy(bind)
        _backfill(bind, migration)
        assert reconcile._run_pre_drop(bind, migration, sample=3) == 0

    with engine.begin() as bind:
        for name in ("TRANSFER_HISTORY", "TRANSFER_BLACKLIST", "SYNC_HISTORY"):
            bind.execute(sa.text(f'DROP TABLE "{name}"'))
        assert reconcile._run_post_drop(bind, sample=3) == 0

    out = capsys.readouterr().out
    assert "'business_without_event': 0" in out
