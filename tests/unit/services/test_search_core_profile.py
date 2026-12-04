from app.services.search_web_entry import needs_local_profile_target


def test_core_profiles_use_metadata_identification():
    for profile in ("", "default", "anime", "movie", "series", "tv"):
        assert not needs_local_profile_target(profile)


def test_plugin_profiles_keep_local_target():
    assert needs_local_profile_target("javdb")
    assert needs_local_profile_target("fc2")
