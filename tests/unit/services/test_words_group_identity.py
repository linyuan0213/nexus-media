"""词组写入必须把统一身份字段传到仓储，不能只写 TMDBID。"""

from app.services.words_service import WordsService


class _Repo:
    def __init__(self):
        self.kwargs = {}

    def insert_custom_word_groups(self, **kwargs):
        self.kwargs = kwargs
        return True


def test_insert_custom_word_groups_passes_identity_fields():
    svc = object.__new__(WordsService)
    svc.group_repo = _Repo()
    svc._refresh = lambda: None  # type: ignore[method-assign]

    svc.insert_custom_word_groups(
        title="Demo",
        year="2026",
        gtype=2,
        tmdbid=0,
        season_count=1,
        identity_id="01IDENTITY",
        anchor_provider="douban",
        anchor_external_id="36941153",
        content_profile="anime",
    )

    assert svc.group_repo.kwargs["identity_id"] == "01IDENTITY"
    assert svc.group_repo.kwargs["anchor_provider"] == "douban"
    assert svc.group_repo.kwargs["anchor_external_id"] == "36941153"
