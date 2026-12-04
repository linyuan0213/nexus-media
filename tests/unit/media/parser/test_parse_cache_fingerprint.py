"""解析缓存必须随解析器源码变化自动失效。"""

from app.media.parser.parse_cache import _PARSER_FINGERPRINT, ParseCache


def test_parse_cache_key_contains_parser_fingerprint():
    key = ParseCache._key("title", None, None)
    assert _PARSER_FINGERPRINT in key
    assert key.startswith("parse:v8:")
