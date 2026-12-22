from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

from app.events import Event
from app.events.payloads import DownloadCompletedPayload
from app.services.transfer.handlers import handle_download_completed


def test_download_completed_uses_string_ids_and_forwards_anchor_hints():
    history = SimpleNamespace(
        title="名侦探柯南：剧场版",
        year="2026",
        media_type="movie",
        tmdb_id="1545621",
        poster="https://img/poster.jpg",
        season_episode="",
        season_number=None,
        episode_number=None,
        identity_id="identity-anime-movie",
        anchor_provider="tmdb",
        anchor_external_id="1545621",
        content_profile="default",
        user_id=7,
    )
    repo = MagicMock()

    def get_by_downloader(downloader_id, task_id):
        assert isinstance(downloader_id, str)
        assert isinstance(task_id, str)
        assert (downloader_id, task_id) == ("1", "9001")
        return history

    repo.get_by_downloader.side_effect = get_by_downloader
    factory = MagicMock()
    factory.get_downloader_conf.return_value = {"name": "qb", "rmt_mode": "copy"}
    factory.get_client.return_value = MagicMock()
    queue = MagicMock()
    queue.submit.return_value = True
    gateway = MagicMock()
    gateway.cached_details.return_value = None

    event = Event(
        event_type="download.completed",
        payload=DownloadCompletedPayload(
            downloader_id=cast(Any, 1), task_id=cast(Any, 9001), path="/downloads/movie", name="qb"
        ),
    )
    handle_download_completed(
        event,
        download_client_factory=factory,
        transfer_pipeline=MagicMock(),
        download_history_repo=repo,
        transfer_queue_service=queue,
        metadata_gateway=gateway,
    )

    payload = queue.submit.call_args.args[0]
    assert payload["media_type"] == "movie"
    assert payload["anchor_provider"] == "tmdb"
    assert payload["anchor_external_id"] == "1545621"
    assert payload["identity_id"] == "identity-anime-movie"
    assert payload["title"] == "名侦探柯南：剧场版"
    assert payload["year"] == "2026"
    assert payload["poster"] == "https://img/poster.jpg"
    assert payload["provider_data"] is None
