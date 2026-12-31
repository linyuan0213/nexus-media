"""规则标注器：为真实 PT 标题生成银标（字符级 span）.

仅用于数据生成，不是线上推理路径；正则可以覆盖的高置信度字段继续保留给规则。
"""

from __future__ import annotations

import re
import unicodedata

from .labels import FIELDS

YEAR_RE = re.compile(r"(?<![\d.])(?:19|20)\d{2}(?![\d.])")
SEASON_RES = [
    re.compile(r"[Ss]\d{4}(?=[Ee]\d|\s|$)"),
    re.compile(r"[Ss]\d{1,2}\s*-\s*[Ss]\d{1,2}"),
    re.compile(r"[Ss](\d{1,2})(?=[Ee]\d|\s|$)"),
    re.compile(r"第\s*([0-9零一二三四五六七八九十]{1,3})\s*季"),
    re.compile(r"[Ss]eason[\s._-]*(\d{1,2})"),
]
EPISODE_RES = [
    re.compile(r"\bEP(\d{1,3})\b"),
    re.compile(r"[Ee](\d{1,3})(?:\s*[-~]\s*[Ee]?(\d{1,3}))?"),
    re.compile(r"第\s*(\d{1,3})\s*[集话]"),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b"),
    re.compile(r"[-–—]\s*(\d{1,2})(?=\s*(?:\[|$|\s))"),
]
GROUP_PREFIX_RE = re.compile(r"^\s*[\[【]([A-Za-z0-9][A-Za-z0-9 _.\-]{0,30}?)[\]】]")
GROUP_SUFFIX_RE = re.compile(r"-([A-Za-z0-9][A-Za-z0-9_.@]{1,30})\s*$")
NON_GROUP_SUFFIXES = {
    "dl",
    "rip",
    "web",
    "web-dl",
    "webrip",
    "bluray",
    "bdrip",
    "hdtv",
    "hd",
    "x264",
    "x265",
    "h264",
    "h265",
    "hevc",
    "avc",
    "aac",
    "aac2.0",
    "ac3",
    "ddp",
    "eac3",
    "dts",
    "flac",
    "mp4",
    "mkv",
    "avi",
    "ts",
    "m2ts",
    "cht",
    "chs",
    "big5",
    "gb",
    "baha",
    "nf",
    "amzn",
    "dsnp",
    "hbo",
    "hulu",
    "tx",
    "iqiyi",
    "youku",
    "mgtv",
    "hdr",
    "hdr10",
    "dv",
    "sdr",
    "uhd",
    "4k",
    "8k",
    "complete",
    "atmos",
}
TECH_TOKENS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\d{3,4}p|\d{3,4}i|8K|4K|UHD|WEB-DL|WEBRip|BluRay|BDRip|HDTV|HDR10\+?|HDR|DV|SDR|"
    r"H\.26[45]|H26[45]|HEVC|AVC|x26[45]|AAC2?\.?\d?|AC3|DDP\d?(?:\.\d)?|DDP|EAC3|DTS(?:-HD)?(?:\s*MA)?|"
    r"MA\d(?:\.\d)?|TrueHD|FLAC|MP3|Atmos|"
    r"Baha|NF|Netflix|AMZN|DSNP|HBO|Hulu|TX|IQIYI|IQ|Youku|MGTV|Tencent|Viu|FriDay|CR|"
    r"CHT|CHS|BIG5|GB|简体|繁体|MP4|MKV|AVI|TS|M2TS|"
    r"COMPLETE|Complete|全集|全\d+集|合集|季包|剧场版|OVA|OAD|SP)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
BRACKET_RE = re.compile(r"[\[【][^\[\]【】]{1,40}[\]】]")
_MASK = "\x00"
_SEPARATORS = " .-_/·:："


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def label_title(raw_title: str) -> list[tuple[int, int, str]]:
    """返回 [(start, end, FIELD)]，字段覆盖 TITLE/YEAR/SEASON/EPISODE/RELEASE_GROUP.

    银标启发式：先定位确定性字段并屏蔽技术规格，剩余连续文本按 '/' 拆成片名变体。
    """
    text = _normalize(raw_title)
    spans: list[tuple[int, int, str]] = []
    masked = list(text)

    def mask(start: int, end: int) -> None:
        for pos in range(max(0, start), min(len(text), end)):
            masked[pos] = _MASK

    def add(start: int, end: int, field: str) -> None:
        if end > start:
            spans.append((start, end, field))
            mask(start, end)

    m = GROUP_PREFIX_RE.search(text)
    if m:
        add(m.start(1), m.end(1), "RELEASE_GROUP")
        mask(m.start(), m.end())
    else:
        m = GROUP_SUFFIX_RE.search(text)
        if m and m.group(1).lower() not in NON_GROUP_SUFFIXES:
            add(m.start(1), m.end(1), "RELEASE_GROUP")

    for regex in SEASON_RES:
        for m in regex.finditer(text):
            add(m.start(), m.end(), "SEASON")
            break

    for regex in EPISODE_RES:
        for m in regex.finditer(text):
            if masked[m.start()] == _MASK:
                continue
            add(m.start(), m.end(), "EPISODE")
            break

    for m in YEAR_RE.finditer(text):
        if masked[m.start()] != _MASK:
            add(m.start(), m.end(), "YEAR")
            break

    for m in BRACKET_RE.finditer(text):
        if TECH_TOKENS_RE.search(m.group()):
            mask(m.start(), m.end())
    for m in TECH_TOKENS_RE.finditer(text):
        mask(m.start(), m.end())

    # 剩余连续文本为片名；保留内部空格，只清理边缘分隔符。
    start = 0
    for index, char in enumerate("".join(masked) + _MASK):
        if char != _MASK:
            continue
        seg_start, seg_end = start, index
        while seg_start < seg_end and text[seg_start] in _SEPARATORS:
            seg_start += 1
        while seg_end > seg_start and text[seg_end - 1] in _SEPARATORS:
            seg_end -= 1
        if seg_end > seg_start:
            # '/' 分隔多个等价片名，各自独立成 TITLE 跨度。
            part_start = seg_start
            for pos in range(seg_start, seg_end + 1):
                if pos == seg_end or text[pos] == "/":
                    left, right = part_start, pos
                    while left < right and text[left] in _SEPARATORS:
                        left += 1
                    while right > left and text[right - 1] in _SEPARATORS:
                        right -= 1
                    if right > left:
                        spans.append((left, right, "TITLE"))
                    part_start = pos + 1
        start = index + 1

    spans.sort(key=lambda item: item[0])
    return spans


def labeled_text(raw_title: str, spans: list[tuple[int, int, str]]) -> dict:
    """调试辅助：返回带标注的字段文本."""
    return {field: [raw_title[start:end] for start, end, f in spans if f == field] for field in FIELDS}
