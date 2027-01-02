import os

import regex as re

import log
from app.core.settings import settings
from app.domain.media_types import ProviderMediaType
from app.domain.media_utils import is_media_path
from app.domain.word_processor import get_words_info, process_title
from app.media.models import MediaInfo
from app.media.parser.provider import get_parser_provider
from app.media.title_model_feedback import get_title_model_feedback_collector


def _record_title_model_feedback(
    source: str,
    raw_title: str,
    parsed,
    diagnostics: dict | None,
) -> None:
    if not diagnostics:
        return
    media_cfg = settings.get("media") or {}
    if not media_cfg.get("title_model_feedback_enabled", True):
        return
    try:
        get_title_model_feedback_collector().record(
            source=source,
            raw_title=raw_title,
            reasons=list(diagnostics.get("reasons") or []),
            model_result=diagnostics.get("model_result"),
            regex_result=diagnostics.get("regex_result"),
            final_result=parsed,
        )
    except Exception as exc:  # noqa: BLE001 - 样本收集失败不能影响标题解析
        log.debug(f"[Meta]标题模型反馈样本写入失败: {exc}")


def meta_info(
    title: str,
    subtitle: str | None = None,
    mtype: ProviderMediaType | None = None,
    *,
    use_plugin_profiles: bool = True,
    use_title_model: bool | None = None,
    feedback_source: str | None = None,
) -> MediaInfo:
    org_title = title
    if title:
        # 路径 → 取文件名；裸数字文件名(1.mp4) → 父目录作标题
        # 区分真路径（含目录层级）和标题中的 " / " 分隔符
        if is_media_path(title):
            parent = os.path.basename(os.path.dirname(title)).strip()
            title = os.path.basename(title)
            if parent and re.fullmatch(r"\d+\.\w+", title, re.IGNORECASE):
                subtitle = title
                title = parent
            elif parent and parent not in (".", "/", ""):
                subtitle = subtitle or parent
        title = re.sub(r"\|\d+(\|\d+)?$", "", title)
        # 剥离站点/发布站标记（www 前缀、[domain.tld]、裸域名水印）
        cleaned = re.sub(
            r"(?i)(?:"
            r"www[\s.][\w-]+(?:\.[a-z]{2,6})?"
            r"|\[[\w.-]+\.[a-z]{2,6}\]"
            r"|(?:^|[\s-])[\w-]+\.(?:com|net|org|tv|cc|me|io|to|st|sx|la|ws|xyz|top|club|info|pw)\b"
            r"|pthdtv|qqhdtv|剧集网发布"
            r")",
            " ",
            title,
        )
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned != title:
            title = cleaned

    words = get_words_info()
    rev_title, msg, used_info = process_title(words, title)
    if subtitle:
        subtitle, _, _ = process_title(words, subtitle)

    if msg:
        for msg_item in msg:
            log.warn(f"[Meta]{msg_item}")

    parser = get_parser_provider().get(
        use_title_model=use_title_model,
        use_plugin_profiles=use_plugin_profiles,
    )
    if feedback_source and parser.title_model_available:
        parsed, diagnostics = parser.parse_with_diagnostics(rev_title, subtitle or "")
        _record_title_model_feedback(feedback_source, rev_title, parsed, diagnostics)
    else:
        parsed = parser.parse(rev_title, subtitle or "")
    if parsed:
        if mtype == ProviderMediaType.ANIME:
            parsed.type = ProviderMediaType.ANIME
        media_info = MediaInfo.from_parser(parsed)
    else:
        media_info = MediaInfo()

    if subtitle:
        media_info.init_subtitle(subtitle)
        media_info.subtitle = subtitle

    media_info.org_string = org_title
    media_info.rev_string = rev_title
    media_info.ignored_words = used_info.get("ignored")
    media_info.replaced_words = used_info.get("replaced")
    media_info.offset_words = used_info.get("offset")

    if media_info.begin_episode and org_title:
        if re.search(rf"{media_info.begin_episode}\s*(FPS|HZ)", org_title, re.IGNORECASE):
            media_info.begin_episode = None
            media_info.end_episode = None
            media_info.total_episodes = 0

    if not media_info.year:
        for source in (subtitle, org_title):
            if source:
                year_match = re.search(r"(?<![_\d])(19\d{2}|20[0-4]\d)(?!\d)", str(source))
                if year_match:
                    media_info.year = year_match.group(1)
                    break

    # 音频文件识别：无季集 + 标题含音频特征且无视频编码 → 非影视内容，不参与匹配
    if (
        not media_info.begin_episode
        and not media_info.begin_season
        and not re.search(
            r"(?i)\b(?:h\.?26[45]|x\.?26[45]|hevc|av1|mpeg|theora|wmv)",
            org_title,
        )
        and re.search(
            r"(?i)\b(?:flac|wav|mp3|aac|ape|dsd|dts|alac|ogg|wma|opus)\b"
            r"|(?:Hi[-\s]?Res|24\s*bit|96\s*kHz|192\s*kHz|lossless|无损|音频|音乐专辑)"
            r"|USB.*(?:FLAC|WAV|変換|convert)",
            org_title,
        )
    ):
        media_info.cn_name = None
        media_info.en_name = None
        media_info.type = ProviderMediaType.UNKNOWN

    return media_info
