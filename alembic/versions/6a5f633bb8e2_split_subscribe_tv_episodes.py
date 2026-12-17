"""split subscribe tv episodes

Revision ID: 6a5f633bb8e2
Revises: a7d1434b2c63
Create Date: 2026-11-21 16:15:00.000000

把 SUBSCRIBE_TV_EPISODES.EPISODES 的 CSV 集号拆成
SUBSCRIBE_TV_EPISODE_ITEMS 子表，每行一个 int 集号。
"""

from __future__ import annotations

import re

import sqlalchemy as sa

from alembic import op

revision = "6a5f633bb8e2"
down_revision = "a7d1434b2c63"
branch_labels = None
depends_on = None

_EPISODE_RANGE_RE = re.compile(r"(?i)E(?:P)?\s*0*(\d+)(?:\s*[-~至]\s*E?\s*0*(\d+))?")
_PLAIN_RE = re.compile(r"^\s*0*(\d+)\s*$")


def _parse_items(value: object) -> list[int]:
    text = str(value or "").strip()
    if not text:
        return []
    result: set[int] = set()
    for chunk in re.split(r"[,，\s]+", text):
        if not chunk:
            continue
        plain = _PLAIN_RE.match(chunk)
        if plain:
            number = int(plain.group(1))
            if number > 0:
                result.add(number)
            continue
        match = _EPISODE_RANGE_RE.search(chunk)
        if not match:
            continue
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        if start <= 0:
            continue
        if end < start:
            end = start
        result.update(range(start, min(end, start + 500) + 1))
    return sorted(result)


def _has_table(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if not _has_table("SUBSCRIBE_TV_EPISODE_ITEMS"):
        op.create_table(
            "SUBSCRIBE_TV_EPISODE_ITEMS",
            sa.Column("ID", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("RSSID", sa.String(255), nullable=False),
            sa.Column("EPISODE", sa.Integer(), nullable=False),
        )
        op.create_index(
            "UQ_SUBSCRIBE_TV_EPISODE_ITEM",
            "SUBSCRIBE_TV_EPISODE_ITEMS",
            ["RSSID", "EPISODE"],
            unique=True,
        )
        op.create_index(
            "INDX_SUBSCRIBE_TV_EPISODE_ITEM_RSSID",
            "SUBSCRIBE_TV_EPISODE_ITEMS",
            ["RSSID"],
            unique=False,
        )

    if not _has_table("SUBSCRIBE_TV_EPISODES"):
        return
    meta = sa.MetaData()
    parent = sa.Table("SUBSCRIBE_TV_EPISODES", meta, autoload_with=op.get_bind())
    columns = {str(column.name) for column in parent.columns}
    if "EPISODES" not in columns:
        return
    items = sa.Table("SUBSCRIBE_TV_EPISODE_ITEMS", meta, autoload_with=op.get_bind())
    connection = op.get_bind()
    rows = connection.execute(sa.select(parent.c.ID, parent.c.RSSID, parent.c.EPISODES)).mappings().all()
    payload: list[dict[str, object]] = []
    for row in rows:
        numbers = _parse_items(row.get("EPISODES"))
        if not numbers:
            continue
        rssid = str(row.get("RSSID") or "").strip()
        if not rssid:
            continue
        if rssid.isdigit():
            rssid = str(int(rssid))
        payload.extend({"RSSID": rssid, "EPISODE": number} for number in numbers)
    if payload:
        existing = {
            (str(item[0]), int(item[1])) for item in connection.execute(sa.select(items.c.RSSID, items.c.EPISODE)).all()
        }
        seen = set(existing)
        deduped: list[dict[str, object]] = []
        for item in payload:
            key = (str(item["RSSID"]), int(str(item["EPISODE"])))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        for start in range(0, len(deduped), 500):
            connection.execute(items.insert(), deduped[start : start + 500])

    with op.batch_alter_table("SUBSCRIBE_TV_EPISODES") as batch:
        batch.drop_column("EPISODES")


def downgrade() -> None:
    if not _has_table("SUBSCRIBE_TV_EPISODES"):
        return
    meta = sa.MetaData()
    parent = sa.Table("SUBSCRIBE_TV_EPISODES", meta, autoload_with=op.get_bind())
    columns = {str(column.name) for column in parent.columns}
    if "EPISODES" not in columns:
        with op.batch_alter_table("SUBSCRIBE_TV_EPISODES") as batch:
            batch.add_column(sa.Column("EPISODES", sa.Text(), nullable=True))
        parent = sa.Table("SUBSCRIBE_TV_EPISODES", sa.MetaData(), autoload_with=op.get_bind())

    connection = op.get_bind()
    if _has_table("SUBSCRIBE_TV_EPISODE_ITEMS"):
        items = sa.Table("SUBSCRIBE_TV_EPISODE_ITEMS", sa.MetaData(), autoload_with=connection)
        grouped: dict[str, list[int]] = {}
        for rssid, episode in connection.execute(sa.select(items.c.RSSID, items.c.EPISODE)).all():
            grouped.setdefault(str(rssid), []).append(int(episode))
        for rssid, numbers in grouped.items():
            value = ",".join(str(number) for number in sorted(set(numbers)))
            connection.execute(
                parent.update().where(sa.cast(parent.c.RSSID, sa.String(255)) == str(rssid)).values(EPISODES=value)
            )
        items.drop(connection)
