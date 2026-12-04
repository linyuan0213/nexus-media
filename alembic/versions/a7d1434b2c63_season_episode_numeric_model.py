"""season episode numeric model

Revision ID: a7d1434b2c63
Revises: f8efd224040f
Create Date: 2026-11-21 15:39:57.584746

季/集数值化：新增 SEASON_NUMBER / EPISODE_NUMBER / EPISODE_END，
从旧字符串列回填；旧字符串列保留为显示字段。

回填策略：
- 可解析：写入数值列，并把旧显示列规范化为 S## / S## E## / S## E##-E##
- 季包（S23）：仅写季号，集号留空
- 无法解析：数值列留空，旧字符串原样保留，不静默丢弃
"""

from __future__ import annotations

import re

import sqlalchemy as sa

from alembic import op

revision = "a7d1434b2c63"
down_revision = "f8efd224040f"
branch_labels = None
depends_on = None

_SEASON_RE = re.compile(r"(?:S|Season|第)\s*0*(\d+)", flags=re.IGNORECASE)
_PLAIN_RE = re.compile(r"^\s*0*(\d+)\s*$")
_PAIR_RE = re.compile(r"(?i)S\s*0*(\d+)\s*[._\s-]*E(?:P)?\s*0*(\d+)(?:\s*[-~至]\s*E?\s*0*(\d+))?")
_EPISODE_RE = re.compile(r"(?i)(?:E|EP|Episode|第)\s*0*(\d+)")
_EPISODE_RANGE_RE = re.compile(r"(?i)(?:^|[\s._-])E(?:P)?\s*0*(\d+)(?:\s*[-~至]\s*E?\s*0*(\d+))?")


def _positive(value: int | None) -> int | None:
    return value if value is not None and value > 0 else None


def _season_number(value: object) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    plain = _PLAIN_RE.match(text)
    if plain:
        return _positive(int(plain.group(1)))
    match = _SEASON_RE.search(text)
    return _positive(int(match.group(1))) if match else None


def _episode_number(value: object) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    plain = _PLAIN_RE.match(text)
    if plain:
        return _positive(int(plain.group(1)))
    match = _EPISODE_RE.search(text)
    return _positive(int(match.group(1))) if match else None


def _episode_range(value: object) -> tuple[int | None, int | None]:
    if value is None:
        return (None, None)
    text = str(value).strip()
    if not text:
        return (None, None)
    plain = _PLAIN_RE.match(text)
    if plain:
        number = _positive(int(plain.group(1)))
        return (number, number)
    match = _EPISODE_RANGE_RE.search(text) or _EPISODE_RE.search(text)
    if not match:
        return (None, None)
    start = _positive(int(match.group(1)))
    if start is None:
        return (None, None)
    end = _positive(int(match.group(2))) if len(match.groups()) >= 2 and match.group(2) else start
    return (start, end if end and end >= start else start)


def _parse_pair(value: object) -> tuple[int | None, int | None, int | None]:
    if value is None:
        return (None, None, None)
    text = str(value).strip()
    if not text:
        return (None, None, None)
    match = _PAIR_RE.search(text)
    if match:
        season = _positive(int(match.group(1)))
        start = _positive(int(match.group(2)))
        end = _positive(int(match.group(3))) if match.group(3) else start
        return (season, start, end if end and start and end >= start else start)
    season = _season_number(text)
    if _PLAIN_RE.match(text):
        return (season, None, None)
    start, end = _episode_range(text)
    return (season, start, end)


def _season_label(value: object) -> str:
    number = _season_number(value)
    return f"S{number:02d}" if number is not None else ""


def _episode_label(start: object, end: object | None = None) -> str:
    first = _episode_number(start)
    if first is None:
        return ""
    last = _episode_number(end) if end is not None else first
    if last is None or last <= first:
        return f"E{first:02d}"
    return f"E{first:02d}-E{last:02d}"


def _pair_label(season: object, start: object, end: object | None = None) -> str:
    season_text = _season_label(season)
    episode_text = _episode_label(start, end)
    if season_text and episode_text:
        return f"{season_text} {episode_text}"
    return season_text or episode_text


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return name in _inspector().get_table_names()


def _columns(table: str) -> set[str]:
    if not _has_table(table):
        return set()
    return {str(column["name"]) for column in _inspector().get_columns(table)}


def _index_names(table: str) -> set[str]:
    if not _has_table(table):
        return set()
    return {str(index["name"]) for index in _inspector().get_indexes(table) if index.get("name")}


def _add_columns(table: str, columns: tuple[str, ...]) -> None:
    if not _has_table(table):
        return
    existing = _columns(table)
    for name in columns:
        if name not in existing:
            op.add_column(table, sa.Column(name, sa.Integer(), nullable=True))


def _drop_column(table: str, name: str) -> None:
    if name not in _columns(table):
        return
    # SQLite 不支持直接 DROP COLUMN 的旧版本，batch 模式会重建表；MySQL 同样兼容
    with op.batch_alter_table(table) as batch:
        batch.drop_column(name)


def _create_index(table: str, name: str, column: str) -> None:
    if not _has_table(table) or column not in _columns(table):
        return
    if name in _index_names(table):
        return
    op.create_index(name, table, [column], unique=False)


def _drop_index(table: str, name: str) -> None:
    if name in _index_names(table):
        op.drop_index(name, table_name=table)


def _replace_subscribe_tv_unique_index() -> None:
    """唯一约束从显示列 SEASON 切到数值列 SEASON_NUMBER."""
    if not _has_table("SUBSCRIBE_TVS") or "SEASON_NUMBER" not in _columns("SUBSCRIBE_TVS"):
        return
    _drop_index("SUBSCRIBE_TVS", "UQ_SUBSCRIBE_TVS_USER_ANCHOR_SEASON")
    names = _index_names("SUBSCRIBE_TVS")
    if "UQ_SUBSCRIBE_TVS_USER_ANCHOR_SEASON_NUMBER" not in names:
        op.create_index(
            "UQ_SUBSCRIBE_TVS_USER_ANCHOR_SEASON_NUMBER",
            "SUBSCRIBE_TVS",
            ["USER_ID", "ANCHOR_PROVIDER", "ANCHOR_EXTERNAL_ID", "SEASON_NUMBER"],
            unique=True,
        )


def _rows(connection, table: str):
    meta = sa.MetaData()
    reflected = sa.Table(table, meta, autoload_with=connection)
    return reflected, connection.execute(sa.select(reflected)).mappings().all()


def _backfill_subscribe(connection) -> None:
    for table_name, has_display in (("SUBSCRIBE_TVS", True), ("SUBSCRIBE_HISTORY", True)):
        if not _has_table(table_name):
            continue
        table, rows = _rows(connection, table_name)
        for row in rows:
            old = row.get("SEASON")
            number = _season_number(old)
            if number is None:
                continue
            values: dict[str, object] = {"SEASON_NUMBER": number}
            if has_display:
                values["SEASON"] = _season_label(number)
            connection.execute(table.update().where(table.c.ID == row["ID"]).values(**values))


def _backfill_torrents(connection) -> None:
    if not _has_table("SUBSCRIBE_TORRENTS"):
        return
    table, rows = _rows(connection, "SUBSCRIBE_TORRENTS")
    for row in rows:
        season, start, end = _parse_pair(row.get("SEASON"))
        values: dict[str, object] = {}
        if season is not None:
            values["SEASON_NUMBER"] = season
        episode_start, episode_end = _episode_range(row.get("EPISODE"))
        if episode_start is None:
            episode_start, episode_end = start, end
        if episode_start is not None:
            values["EPISODE_NUMBER"] = episode_start
            values["EPISODE_END"] = episode_end
        if values:
            connection.execute(table.update().where(table.c.ID == row["ID"]).values(**values))


def _backfill_pair_table(connection, table_name: str, display_column: str, trust_display: bool) -> None:
    if not _has_table(table_name):
        return
    table, rows = _rows(connection, table_name)
    for row in rows:
        season, start, end = _parse_pair(row.get(display_column))
        values: dict[str, object] = {}
        if season is not None:
            values["SEASON_NUMBER"] = season
        if start is not None:
            values["EPISODE_NUMBER"] = start
            values["EPISODE_END"] = end
        if trust_display and values:
            values[display_column] = _pair_label(season, start, end)
        if values:
            connection.execute(table.update().where(table.c.ID == row["ID"]).values(**values))


def _backfill_search(connection) -> None:
    if not _has_table("SEARCH_RESULT_INFO"):
        return
    table, rows = _rows(connection, "SEARCH_RESULT_INFO")
    for row in rows:
        season = _season_number(row.get("SEASON")) or _season_number(row.get("ES_STRING"))
        start, end = _episode_range(row.get("EPISODE"))
        if start is None:
            start, end = _episode_range(row.get("ES_STRING"))
        if season is None and start is None:
            continue
        values: dict[str, object] = {}
        if season is not None:
            values["SEASON_NUMBER"] = season
            values["SEASON"] = _season_label(season)
        if start is not None:
            values["EPISODE_NUMBER"] = start
            values["EPISODE_END"] = end
            values["EPISODE"] = _episode_label(start, end)
            values["ES_STRING"] = _pair_label(season, start, end)
        elif season is not None:
            values["ES_STRING"] = _season_label(season)
        connection.execute(table.update().where(table.c.ID == row["ID"]).values(**values))


def _backfill_library(connection) -> None:
    if not _has_table("LIBRARY_MEDIA_METADATA"):
        return
    table, rows = _rows(connection, "LIBRARY_MEDIA_METADATA")
    for row in rows:
        season = _season_number(row.get("SEASON"))
        start, end = _episode_range(row.get("EPISODE"))
        values: dict[str, object] = {}
        if season is not None:
            values["SEASON_NUMBER"] = season
        if start is not None:
            values["EPISODE_NUMBER"] = start
            values["EPISODE_END"] = end
        if values:
            connection.execute(table.update().where(table.c.ID == row["ID"]).values(**values))


def upgrade() -> None:
    _add_columns("SUBSCRIBE_HISTORY", ("SEASON_NUMBER",))
    _add_columns("SUBSCRIBE_TVS", ("SEASON_NUMBER",))
    _add_columns("SUBSCRIBE_TORRENTS", ("SEASON_NUMBER", "EPISODE_NUMBER", "EPISODE_END"))
    _add_columns("TRANSFER_HISTORY", ("SEASON_NUMBER", "EPISODE_NUMBER", "EPISODE_END"))
    _add_columns("DOWNLOAD_HISTORY", ("SEASON_NUMBER", "EPISODE_NUMBER", "EPISODE_END"))
    _add_columns("SEARCH_RESULT_INFO", ("SEASON_NUMBER", "EPISODE_NUMBER", "EPISODE_END"))
    _add_columns("LIBRARY_MEDIA_METADATA", ("SEASON_NUMBER", "EPISODE_NUMBER", "EPISODE_END"))

    _create_index("SUBSCRIBE_HISTORY", "ix_SUBSCRIBE_HISTORY_SEASON_NUMBER", "SEASON_NUMBER")
    _create_index("SUBSCRIBE_TVS", "ix_SUBSCRIBE_TVS_SEASON_NUMBER", "SEASON_NUMBER")
    _create_index("TRANSFER_HISTORY", "ix_TRANSFER_HISTORY_SEASON_NUMBER", "SEASON_NUMBER")
    _create_index("DOWNLOAD_HISTORY", "ix_DOWNLOAD_HISTORY_SEASON_NUMBER", "SEASON_NUMBER")
    _create_index("SEARCH_RESULT_INFO", "ix_SEARCH_RESULT_INFO_SEASON_NUMBER", "SEASON_NUMBER")

    connection = op.get_bind()
    _backfill_subscribe(connection)
    _backfill_torrents(connection)
    _backfill_pair_table(connection, "TRANSFER_HISTORY", "SEASON_EPISODE", trust_display=True)
    _backfill_pair_table(connection, "DOWNLOAD_HISTORY", "SE", trust_display=True)
    _backfill_search(connection)
    _backfill_library(connection)
    _replace_subscribe_tv_unique_index()


def downgrade() -> None:
    _drop_index("SUBSCRIBE_TVS", "UQ_SUBSCRIBE_TVS_USER_ANCHOR_SEASON_NUMBER")
    if _has_table("SUBSCRIBE_TVS") and "SEASON" in _columns("SUBSCRIBE_TVS"):
        if "UQ_SUBSCRIBE_TVS_USER_ANCHOR_SEASON" not in _index_names("SUBSCRIBE_TVS"):
            op.create_index(
                "UQ_SUBSCRIBE_TVS_USER_ANCHOR_SEASON",
                "SUBSCRIBE_TVS",
                ["USER_ID", "ANCHOR_PROVIDER", "ANCHOR_EXTERNAL_ID", "SEASON"],
                unique=True,
            )
    _drop_index("SEARCH_RESULT_INFO", "ix_SEARCH_RESULT_INFO_SEASON_NUMBER")
    _drop_index("DOWNLOAD_HISTORY", "ix_DOWNLOAD_HISTORY_SEASON_NUMBER")
    _drop_index("TRANSFER_HISTORY", "ix_TRANSFER_HISTORY_SEASON_NUMBER")
    _drop_index("SUBSCRIBE_TVS", "ix_SUBSCRIBE_TVS_SEASON_NUMBER")
    _drop_index("SUBSCRIBE_HISTORY", "ix_SUBSCRIBE_HISTORY_SEASON_NUMBER")

    for table, columns in (
        ("LIBRARY_MEDIA_METADATA", ("EPISODE_END", "EPISODE_NUMBER", "SEASON_NUMBER")),
        ("SEARCH_RESULT_INFO", ("EPISODE_END", "EPISODE_NUMBER", "SEASON_NUMBER")),
        ("DOWNLOAD_HISTORY", ("EPISODE_END", "EPISODE_NUMBER", "SEASON_NUMBER")),
        ("TRANSFER_HISTORY", ("EPISODE_END", "EPISODE_NUMBER", "SEASON_NUMBER")),
        ("SUBSCRIBE_TORRENTS", ("EPISODE_END", "EPISODE_NUMBER", "SEASON_NUMBER")),
        ("SUBSCRIBE_TVS", ("SEASON_NUMBER",)),
        ("SUBSCRIBE_HISTORY", ("SEASON_NUMBER",)),
    ):
        for name in columns:
            _drop_column(table, name)
