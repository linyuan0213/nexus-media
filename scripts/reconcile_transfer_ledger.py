"""对账旧表与 TRANSFER_LEDGER / TRANSFER_EVENT.

用法：
    uv run python scripts/reconcile_transfer_ledger.py --phase pre-drop
    uv run python scripts/reconcile_transfer_ledger.py --phase post-drop

pre-drop: 旧表仍存在，校验回填无缺失；
post-drop: 旧表已删除，校验账本/事件引用完整性。
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import sqlalchemy as sa

from app.db.repositories.base_repository import BaseRepository

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "ed3fbc920633_backfill_transfer_ledger_from_legacy_.py"
)
_LEGACY_TABLES = ("TRANSFER_HISTORY", "TRANSFER_BLACKLIST", "SYNC_HISTORY")


def _load_migration():
    spec = importlib.util.spec_from_file_location("_transfer_ledger_backfill", _MIGRATION)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载回填迁移: {_MIGRATION}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _expected(migration, bind) -> dict[str, set[str]]:
    expected = {"transfer": set(), "directory_sync": set(), "blacklist": set()}
    if migration._has_table(bind, "TRANSFER_HISTORY"):
        table = migration._reflect(bind, "TRANSFER_HISTORY")
        for row in bind.execute(sa.select(table)).all():
            expected["transfer"].add(migration._history_values(row)["LEDGER_KEY"])
    if migration._has_table(bind, "SYNC_HISTORY"):
        table = migration._reflect(bind, "SYNC_HISTORY")
        for row in bind.execute(sa.select(table)).all():
            expected["directory_sync"].add(migration._sync_values(row)["LEDGER_KEY"])
    if migration._has_table(bind, "TRANSFER_BLACKLIST"):
        table = migration._reflect(bind, "TRANSFER_BLACKLIST")
        for row in bind.execute(sa.select(table)).all():
            expected["blacklist"].add(migration._blacklist_values(row.PATH)["LEDGER_KEY"])
    return expected


def _run_pre_drop(bind, migration, sample: int) -> int:
    expected = _expected(migration, bind)
    ledger = migration._reflect(bind, "TRANSFER_LEDGER")
    event = migration._reflect(bind, "TRANSFER_EVENT")
    report: dict[str, object] = {}
    missing_total = 0
    for origin, keys in expected.items():
        actual = {
            str(row[0]) for row in bind.execute(sa.select(ledger.c.LEDGER_KEY).where(ledger.c.ORIGIN == origin)).all()
        }
        missing = sorted(keys - actual)
        missing_total += len(missing)
        report[f"{origin}_expected"] = len(keys)
        report[f"{origin}_ledger"] = len(actual)
        report[f"{origin}_missing"] = len(missing)
        if sample and missing:
            report[f"{origin}_missing_sample"] = missing[:sample]
    event_keys = {str(row[0]) for row in bind.execute(sa.select(event.c.EVENT_KEY)).all()}
    expected_events: set[str] = set()
    if migration._has_table(bind, "TRANSFER_HISTORY"):
        table = migration._reflect(bind, "TRANSFER_HISTORY")
        for row in bind.execute(sa.select(table)).all():
            values = migration._history_values(row)
            expected_events.add(migration._hash(values["LEDGER_KEY"], "transfer.completed", values["LAST_AT"]))
    if migration._has_table(bind, "SYNC_HISTORY"):
        table = migration._reflect(bind, "SYNC_HISTORY")
        for row in bind.execute(sa.select(table)).all():
            values = migration._sync_values(row)
            expected_events.add(migration._hash(values["LEDGER_KEY"], "sync.completed", ""))
    missing_events = sorted(expected_events - event_keys)
    report["events_expected"] = len(expected_events)
    report["events_missing"] = len(missing_events)
    if sample and missing_events:
        report["events_missing_sample"] = missing_events[:sample]
    report["ok"] = missing_total == 0 and not missing_events
    print(report)
    return 0 if report["ok"] else 1


def _run_post_drop(bind, sample: int) -> int:
    existing = {name for name in _LEGACY_TABLES if name in sa.inspect(bind).get_table_names()}
    ledger = sa.Table("TRANSFER_LEDGER", sa.MetaData(), autoload_with=bind)
    event = sa.Table("TRANSFER_EVENT", sa.MetaData(), autoload_with=bind)
    ledger_ids = {int(row[0]) for row in bind.execute(sa.select(ledger.c.ID)).all()}
    business_ids = {
        int(row[0])
        for row in bind.execute(sa.select(ledger.c.ID).where(ledger.c.ORIGIN.in_(("transfer", "directory_sync")))).all()
    }
    event_rows = bind.execute(sa.select(event.c.LEDGER_ID, event.c.LEDGER_KEY, event.c.EVENT_TYPE)).all()
    orphan_events = [row for row in event_rows if row[0] is not None and int(row[0]) not in ledger_ids]
    ledger_with_event = {int(row[0]) for row in event_rows if row[0] is not None}
    missing_events = sorted(business_ids - ledger_with_event)
    report = {
        "legacy_tables": sorted(existing),
        "ledger_rows": len(ledger_ids),
        "business_rows": len(business_ids),
        "events": len(event_rows),
        "orphan_events": len(orphan_events),
        "business_without_event": len(missing_events),
    }
    if sample:
        report["business_without_event_sample"] = missing_events[:sample]
    report["ok"] = not existing and not orphan_events and not missing_events
    print(report)
    return 0 if report["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("pre-drop", "post-drop"), default="pre-drop")
    parser.add_argument("--sample", type=int, default=0)
    args = parser.parse_args()

    with BaseRepository().readonly() as db:
        bind = db.get_bind()
        if args.phase == "pre-drop":
            return _run_pre_drop(bind, _load_migration(), args.sample)
        return _run_post_drop(bind, args.sample)


if __name__ == "__main__":
    sys.exit(main())
