"""转移统计按 MEDIA_TYPE 统计全部入库记录，私有资源也计入。"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import Base
from app.db.models.transfer import TRANSFERLEDGER
from app.db.repositories.transfer_repository import TransferRepository
from app.db.session import SessionManager
from app.utils.transfer_ledger import placement_keys


def _row(title, profile, source="迅雷", origin="transfer"):
    src_key, dst_key, key = placement_keys(
        source_backend="local",
        source_path="/a",
        source_filename=f"{title}.mkv",
        dest_backend="local",
        dest_path="/b",
        dest_filename=f"{title}.mkv",
    )
    return TRANSFERLEDGER(
        LEDGER_KEY=key,
        SOURCE_KEY=src_key,
        DEST_KEY=dst_key,
        MODE="link",
        MEDIA_TYPE="movie",
        CATEGORY="",
        TMDBID=0,
        TITLE=title,
        YEAR="",
        SOURCE=source,
        SOURCE_PATH="/a",
        SOURCE_FILENAME=f"{title}.mkv",
        DEST_PATH="/b",
        DEST_FILENAME=f"{title}.mkv",
        DEST_BACKEND="local",
        ORIGIN=origin,
        LAST_AT="2026-11-21 12:00:00",
        FIRST_AT="2026-11-21 12:00:00",
        CONTENT_PROFILE=profile,
    )


def test_statistics_counts_private_and_public(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    mgr = SessionManager()
    mgr._engine = engine
    mgr._factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(TransferRepository, "_session_manager", mgr)

    with mgr.session_scope() as db:
        db.add(_row("private", "adult"))
        db.add(_row("public", "movie"))
        db.add(_row("sync-existing", "adult", source="目录同步", origin="directory_sync"))

    assert TransferRepository().get_transfer_statistics(days=0) == [("movie", "2026-11-21", 2)]
