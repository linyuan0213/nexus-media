"""模型推理：标题 → 结构化解析结果（与训练产物配套）."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import cast

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from .labeler import EPISODE_RES, SEASON_RES, TECH_TOKENS_RE, YEAR_RE
from .labels import ID2LABEL

TRADITIONAL_CHARS = set("學會體國劇龍鳳關為麼們來說這麼點開發後還進過萬與長門問聽見車馬貓麗灣臺")
ROMAJI_PARTICLES = {
    "no",
    "wa",
    "ni",
    "ga",
    "wo",
    "de",
    "to",
    "mo",
    "ka",
    "yo",
    "ne",
    "na",
    "da",
    "desu",
    "aru",
    "suru",
    "nai",
    "kimi",
    "koi",
}
ENGLISH_STOPWORDS = {
    "the",
    "a",
    "an",
    "and",
    "of",
    "is",
    "are",
    "i",
    "you",
    "my",
    "me",
    "we",
    "he",
    "she",
    "it",
    "this",
    "that",
    "in",
    "on",
    "at",
    "for",
    "with",
    "as",
    "by",
    "from",
}
TECH_FRAGMENT_RE = re.compile(
    r"^(?:MA\d(?:\.\d)?|DTS(?:-HD)?(?:\s*MA)?|TrueHD|LPCM\d?(?:\.\d)?|DDP?\d?(?:\.\d)?|"
    r"AAC2?\.?\d?|AC3|FLAC|Atmos|H\.26[45]|H26[45]|HEVC|AVC|x26[45]|"
    r"LINE|LPCM|MA|U|V|SDRE|HFR|HQ|LINETV|MGTV|YK|HMAX|Bilibili|iQIYI|Youku|Hulu|"
    r"AMZN|HBO|DSNP|TVING|friDay|Viu|CR|Baha|NF|Netflix|UHD|HDR10?|DV|SDR|\d{2,3}fps|[\d.]+)$",
    re.IGNORECASE,
)
TECH_PATTERNS = {
    "resolution": re.compile(r"\b(?:2160p|1080p|720p|4320p|4K|8K)\b", re.I),
    "source": re.compile(r"\b(?:WEB-DL|WEBRip|BluRay|BDRip|HDTV|DVDRip)\b", re.I),
    "platform": re.compile(r"\b(?:Baha|NF|AMZN|DSNP|HBO|Hulu|TX|IQIYI|Youku|MGTV)\b", re.I),
    "video_codec": re.compile(r"\b(?:H\.264|H\.265|HEVC|AVC|x264|x265)\b", re.I),
    "audio_codec": re.compile(r"\b(?:AAC2\.0|AAC|AC3|DDP\d(?:\.\d)?|DDP|DD\+|EAC3|DTS-HD|DTS|FLAC|Atmos)\b", re.I),
    "container": re.compile(r"\b(?:MP4|MKV|AVI|TS|M2TS)\b", re.I),
}
SUBTITLE_MAP = {"CHT": "zh-Hant", "CHS": "zh-Hans", "BIG5": "zh-Hant", "GB": "zh-Hans"}


def _script(text: str) -> str:
    if re.search(r"[぀-ヿ]", text):
        return "Kana"
    if re.search(r"[一-鿿]", text):
        return "Hant" if TRADITIONAL_CHARS.intersection(text) else "Hans"
    return "Latn"


ENABLE_ALIAS_EXPANSION = False
ENABLE_RAW_ALIASES = False
META_ALIAS_RE = re.compile(
    r"类型|類別|导演|導演|主演|演员|演員|字幕|类别|簡介|简介|评分|評分|地区|地區|集数|集數|全\d+集|更新|压制|壓制|附相關|附相关|專輯|专辑|自壓|自压|字幕[组組]|工作室|制作组|製作組|feat\.?|\bCV\.?|\bas\s|\bfrom\s|Digital|Cover|Remix|Discography"
)


def _looks_like_title(value: str) -> bool:
    text = value.strip(" -_|")
    if len(text) < 3 or len(text) > 80:
        return False
    if not re.search(r"[A-Za-z一-鿿぀-ヿ가-힯]", text):
        return False
    if META_ALIAS_RE.search(text) or TECH_TOKENS_RE.fullmatch(text):
        return False
    return True


def _expand_variant_text(value: str) -> list[str]:
    """拆分片名内的 | 别名、括号别名、空格连接的双语片名."""
    results = [value.strip()]
    # 1) "A | B" 别名
    if " | " in results[0]:
        head, tail = results[0].split(" | ", 1)
        if _looks_like_title(head) and _looks_like_title(tail):
            results = [head.strip(), tail.strip()]
    # 2) "A (B; C)" / "A（B）" 别名
    match = re.match(r"^(?P<base>.+?)\s*[\(（](?P<alias>[^()（）]+)[\)）]\s*$", results[0])
    if match and _looks_like_title(match.group("base")):
        aliases = [part.strip() for part in re.split(r"[;；/]", match.group("alias")) if _looks_like_title(part)]
        if aliases:
            results = [match.group("base").strip(), *aliases]
    # 3) "中文 English Title"（中文至少 3 字，拉丁部分至少 3 个词）
    match = re.match(r"^(?P<cjk>.*[一-鿿぀-ヿ])\s+(?P<lat>[A-Za-z][A-Za-z0-9:,.!?'’&/\- ]*)$", results[0])
    cjk_chars = len(re.findall(r"[一-鿿぀-ヿ]", match.group("cjk"))) if match else 0
    if (
        match
        and cjk_chars >= 3
        and not re.search(r"[第季集话話]\s*$", match.group("cjk"))
        and len(match.group("lat").split()) >= 3
        and len(match.group("lat")) >= 8
    ):
        results = [match.group("cjk").strip(), match.group("lat").strip()]
    return [item for item in results if item]


def _raw_alias_variants(raw_title: str) -> list[str]:
    """从原文的括号/竖线尾巴补充别名（只取像片名的部分）."""
    aliases: list[str] = []
    for match in re.finditer(r"[\(（]([^()（）]{3,80})[\)）]", raw_title):
        prefix = raw_title[max(0, match.start() - 12) : match.start()]
        if re.search(r"自壓|自压|字幕[组組]|字幕社|工作室|制作组|製作組|漫貓|漫猫|組$|社$", prefix):
            continue
        for part in re.split(r"[;；/]", match.group(1)):
            if _looks_like_title(part):
                aliases.append(part.strip())
    if " | " in raw_title:
        tail = raw_title.rsplit(" | ", 1)[-1]
        if _looks_like_title(tail):
            aliases.append(tail.strip())
    return aliases


def _leading_title_text(raw_title: str) -> str:
    """点分隔标题的前导片名区域（到第一个季/集/年份/技术词为止）."""
    positions = []
    for regex in [*SEASON_RES, *EPISODE_RES, TECH_TOKENS_RE]:
        match = regex.search(raw_title)
        if match:
            positions.append(match.start())
    year_match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", raw_title)
    if year_match:
        positions.append(year_match.start())
    end = min(positions) if positions else len(raw_title)
    return raw_title[:end].strip(" .-_")


def _looks_romaji(text: str) -> bool:
    words = {w.lower().strip(".,!?") for w in text.split()}
    if words & ENGLISH_STOPWORDS:
        return False
    return len(words & ROMAJI_PARTICLES) >= 2


BRACKET_SEGMENT_RE = re.compile(r"[\[【]([^\[\]【】]{1,120})[\]】]")
MUSIC_TAGS = {"WEB", "EAC", "HI-RES", "HIRES", "XLD"}
MUSIC_TYPES = {"ALBUM", "SINGLE", "EP", "OST", "DRAMA", "LIVE"}
META_CONTENT_RE = re.compile(
    r"^(?:\d{6}|\d{8}|\d{5,}|(?-i:[A-Z]{2,6}[-_]?\d{3,}[A-Z0-9_]*)|\d{6,}(?:_HD)?|(?-i:[A-Z]\d{5,}[A-Z0-9_]*)|"
    r"(?-i:R\d[A-Z]{2})|(?-i:[A-Z]{2,4})|(?-i:MOVIEx?\d*))$|"
    r"\d{3,4}p|\d{3,4}i|4K|8K|UHD|kHz|FLAC|MPEG|AVC|HEVC|H264|H\.264|x26[45]|AAC|DTS|TrueHD|"
    r"Atmos|AC3|DDP|REMUX|ISO|HDR|SDR|WEB-DL|WEBRip|BluRay|BDRip|DVDRip|BDMV|DVDISO|HDTVRaw|"
    r"DISCx|BD-BOX|Vol\.|TV\s|COMPLETE|Complete|\d{3,4}x\d{3,4}i?|BDx\d+|DISC[×x]\d+|"
    r"Baha|CHT|CHS|BIG5|MP4|MKV|M2TS|Netflix|AMZN|DSNP|HMAX|Hulu|MGTV|iQIYI|Youku|"
    r"繁日內嵌|简日内嵌|简繁日内嵌|简繁日|繁日|简日|简繁|繁中|简中|内封|内嵌|外挂|外掛|无修正|無修正|CHS_JP|CHT_JP|"
    r"日剧|日劇|新番|月番|番剧|番劇|ViuTV|粵語|粤语|字幕|全集|全\d+集|H26[45]|H\.26[45]|"
    r"TV\+OVA|TV\+SP|日版|JPN\.?Ver|招募|ASMR|WAV|MP3|"
    r"^[\d~\-]+$",
    re.IGNORECASE,
)
GROUP_CONTENT_RE = re.compile(
    r"国漫|日漫|美漫|韩漫|动画|动漫|番剧|压制部|壓制|奶茶屋|字幕社|字幕組|字幕组|工作室|制作组|製作組|汉化组|漢化組|搬运|搬运|整理|[A-Za-z][A-Za-z0-9_.\- ]{0,30}@(?:U2|Nyaa|HDSky|ADWeb|ACM|HDS|JPTV|AnimeBytes|ADE)|字幕组|字幕組|工作室|制作组|製作組|自壓|自压|自製|DIY|Raws|Sub|Team|Fansub|Nyaa|U2|HDSky|WEB$",  # noqa: E501
    re.IGNORECASE,
)
BRACKET_GROUP_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9_.\- ]{0,30}@(?:U2|Nyaa|HDSky|ADWeb|ACM|HDS|JPTV|AnimeBytes|ADE)|"  # noqa: E501
    r"自壓|自压|自製|AI-Raws|Hi-Res|EAC|XLD|\bWeb\b|字幕[组組][^\s\]]*"
)
REGION_CONTENT_RE = re.compile(r"^(?:JPN|JP|USA|US|GER|FRA|ITA|SPA|R\d[A-Z]{2}|Rev|FIN|Fin|\d{6,8})$")


def _bracket_contents(raw_title: str) -> list[str]:
    values = []
    for match in BRACKET_SEGMENT_RE.finditer(raw_title):
        content = match.group(1).strip()
        if content:
            values.append(content)
    return values


def _bracket_title_variants(raw_title: str) -> tuple[list[str], bool]:
    contents = _bracket_contents(raw_title)
    if len(contents) < 2:
        return [], False
    music_like = bool(contents[0].upper() in MUSIC_TAGS or any(c.upper() in MUSIC_TYPES for c in contents))
    candidates = []
    for content in contents:
        upper = content.upper()
        if upper in MUSIC_TAGS or upper in MUSIC_TYPES:
            continue
        if META_CONTENT_RE.search(content) or GROUP_CONTENT_RE.search(content):
            continue
        if music_like and re.search(r"\bfeat\.?\b|\(as\b", content, re.IGNORECASE):
            continue
        if not re.search(r"[A-Za-z一-鿿぀-ヿ]", content):
            continue
        candidates.append(content)
    if music_like:
        return ([max(candidates, key=len)] if candidates else []), True
    if len(candidates) >= 2 and re.fullmatch(r"[A-Za-z0-9@_.\-]{1,20}", candidates[0]):
        candidates = candidates[1:]
    return candidates, False


def _split_variants(text: str) -> list[str]:
    guarded = re.sub(r"(?<=\d)/(?=\d)", "\x02", text)
    parts = [part.strip() for part in re.split(r"\s*[/\\]\s*", guarded)]
    parts = [part.replace("\x02", "/") for part in parts]
    if len(parts) > 1:
        if all(len(part) >= 6 for part in parts):
            return parts
        if all(len(part) >= 3 for part in parts) and any(re.search(r"[一-鿿]", part) for part in parts):
            return parts
    return [text.strip()]


def _bracket_only_prefix(raw_title: str) -> bool:
    """标题是否全部位于前导方括号内（字幕组/音乐结构）."""
    bracket_ranges = [(m.start(), m.end()) for m in BRACKET_SEGMENT_RE.finditer(raw_title)]
    positions = []
    for regex in [*SEASON_RES, *EPISODE_RES, TECH_TOKENS_RE, YEAR_RE]:
        for match in regex.finditer(raw_title):
            if any(match.start() >= start and match.end() <= end for start, end in bracket_ranges):
                continue
            positions.append(match.start())
            break
    end = min(positions) if positions else len(raw_title)
    prefix = raw_title[:end]
    return not BRACKET_SEGMENT_RE.sub("", prefix).strip(" -_|0123456789")


def _slash_variants(raw_title: str) -> list[str]:
    """[字幕组] 中文 / English / 日文 - 集号 结构下的多语言片名."""
    text = raw_title.lstrip()
    while True:
        match = BRACKET_SEGMENT_RE.match(text)
        if not match:
            break
        content = match.group(1).strip()
        if content.upper() in MUSIC_TAGS or META_CONTENT_RE.search(content):
            break
        text = text[match.end() :].lstrip(" -_|")
    positions = []
    for regex in [*EPISODE_RES, TECH_TOKENS_RE, BRACKET_SEGMENT_RE]:
        match = regex.search(text)
        if match:
            positions.append(match.start())
    end = min(positions) if positions else len(text)
    segment = text[:end].strip(" -_|")
    parts = [part.strip(" -_|") for part in re.split(r"\s+/\s*", segment)]
    parts = [part for part in parts if part]
    return parts if len(parts) >= 2 else []


def _strip_aka(text: str) -> str:
    """前置 AKA 只保留主标题."""
    match = re.match(r"\s*AKA[.\s]+", text, re.IGNORECASE)
    if match:
        return text[match.end() :].strip(" .-_")
    return text


def _complete_title(text: str, candidates: list[str]) -> str:
    """模型截断时用更长的括号/斜杠候选补全."""
    folded = text.casefold()
    for candidate in candidates:
        if len(candidate) > len(text) and candidate.casefold().startswith(folded):
            return candidate
    return text


def _variant(text: str) -> dict:
    script = _script(text)
    language = {"Hans": "zh-Hans", "Hant": "zh-Hant", "Kana": "ja"}.get(script)
    kind = "localized" if script in {"Hans", "Hant", "Kana"} else "original"
    if script == "Latn" and _looks_romaji(text):
        language, kind = "ja-Latn", "romanized"
    return {"text": text, "language": language, "script": script, "kind": kind}


def _normalize_variant(text: str) -> tuple[str, int | None]:
    """点分隔标题还原为空格，并回收混进 TITLE 跨度的年份."""
    # 保留 L.A. / S.W.A.T. 这类单字母缩写
    protected = re.sub(
        r"(?<![\w])((?:[A-Za-z]\.){2,})(?=[A-Za-z]|\s|$)",
        lambda match: match.group(1).replace(".", "\x01"),
        text,
    )
    text = re.sub(r"[._]+", " ", protected).replace("\x01", ".")
    text = re.sub(r"\s+", " ", text).strip()
    extracted_year = None
    match = re.search(r"\b((?:19|20)\d{2})\b", text)
    if match:
        remainder = f"{text[: match.start()]} {text[match.end() :]}".strip(" -")
        if remainder:
            extracted_year = int(match.group(1))
            text = remainder
    return text.strip(" -"), extracted_year


def _seasons(text: str) -> list[int]:
    match = re.search(r"[Ss](\d{1,2})\s*-\s*[Ss](\d{1,2})", text)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        return list(range(start, end + 1))
    match = re.search(r"[Ss](?:eason)?[\s._-]*(\d{1,4})", text) or re.search(r"第\s*(\d{1,2})\s*季", text)
    return [int(match.group(1))] if match else []


def _episode_ranges(text: str) -> list[dict[str, int]]:
    match = re.search(r"\bEP(\d{1,3})\s*-\s*EP?(\d{1,3})\b", text)
    if match:
        return [{"start": int(match.group(1)), "end": int(match.group(2))}]
    match = re.search(r"\bEP(\d{1,3})\b", text)
    if match:
        value = int(match.group(1))
        return [{"start": value, "end": value}]
    match = re.fullmatch(r"\s*(\d{1,4})\s*", text)
    if match:
        value = int(match.group(1))
        return [{"start": value, "end": value}]
    match = re.search(r"[Ee](\d{1,3})(?:\s*[-~]\s*[Ee]?(\d{1,3}))?", text)
    if match:
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        return [{"start": start, "end": end}]
    match = re.search(r"(?<!\d)(\d{1,3})\s*[-~]\s*(\d{1,3})(?!\d)", text)
    if match:
        return [{"start": int(match.group(1)), "end": int(match.group(2))}]
    match = re.search(r"第\s*(\d{1,3})\s*[集话]", text)
    if match:
        value = int(match.group(1))
        return [{"start": value, "end": value}]
    match = re.search(r"\b(\d{1,2})x(\d{1,3})\b", text)
    if match:
        value = int(match.group(2))
        return [{"start": value, "end": value}]
    match = re.search(r"[-–—]\s*(\d{1,2})\s*$", text)
    if match:
        value = int(match.group(1))
        return [{"start": value, "end": value}]
    return []


class TitleParser:
    def __init__(self, model_dir: str | Path, max_length: int = 160, enable_fallbacks: bool = True):
        self.model_dir = Path(model_dir)
        self.enable_fallbacks = enable_fallbacks
        self.max_length = max_length
        self.tokenizer = Tokenizer.from_file(str(self.model_dir / "tokenizer.json"))
        if hasattr(self.tokenizer, "enable_truncation"):
            self.tokenizer.enable_truncation(max_length=self.max_length)
        else:
            self.tokenizer.truncation = type(self.tokenizer.truncation)(max_length=self.max_length)
        onnx_path = self.model_dir / "model.int8.onnx"
        if not onnx_path.exists():
            onnx_path = self.model_dir / "model.onnx"
        options = ort.SessionOptions()
        options.intra_op_num_threads = int(os.environ.get("TITLE_MODEL_ORT_INTRA_THREADS", "1"))
        options.inter_op_num_threads = int(os.environ.get("TITLE_MODEL_ORT_INTER_THREADS", "1"))
        self._session = ort.InferenceSession(str(onnx_path), sess_options=options, providers=["CPUExecutionProvider"])
        self._input_names = {item.name for item in self._session.get_inputs()}
        manifest_path = self.model_dir / "manifest.json"
        self.model_version = "nexus-title-model"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.model_version = manifest.get("version", manifest.get("model_version", self.model_version))

    def predict_spans(self, text: str) -> list[dict]:
        normalized = text.replace("【", "[").replace("】", "]")
        encoding = self.tokenizer.encode(normalized)
        offsets = encoding.offsets
        input_ids = np.asarray([encoding.ids], dtype=np.int64)
        attention_mask = np.ones_like(input_ids)
        feeds = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)
        output = self._session.run(None, feeds)[0]
        logits = cast(np.ndarray, output)[0]
        logits = logits - logits.max(axis=-1, keepdims=True)
        exp = np.exp(logits)
        probs = exp / exp.sum(axis=-1, keepdims=True)
        pred_ids = probs.argmax(axis=-1).tolist()
        confidences = probs.max(axis=-1).tolist()
        spans: list[dict] = []
        current = None
        for index, (pred_id, (start, end)) in enumerate(zip(pred_ids, offsets)):
            if start == end:
                continue
            label = ID2LABEL[pred_id]
            if label.startswith("B-") or (label.startswith("I-") and current is None):
                if current:
                    spans.append(current)
                current = {"field": label[2:], "start": start, "end": end, "confidence": confidences[index]}
            elif label.startswith("I-") and current is not None and current["field"] == label[2:]:
                current["end"] = end
                current["confidence"] = min(current["confidence"], confidences[index])
            elif label == "O":
                if current:
                    spans.append(current)
                    current = None
        if current:
            spans.append(current)
        spans = self._postprocess(spans, text)
        processed = []
        for span in spans:
            if span["field"] == "TITLE":
                while span["end"] < len(text) and text[span["end"]] in "！？。…～!?":
                    span["end"] += 1
                # 数字分数（1/2、5/8）被切成两半时补全
                while (
                    span["end"] + 1 < len(text)
                    and text[span["end"]] == "/"
                    and span["end"] > 0
                    and text[span["end"] - 1].isdigit()
                    and text[span["end"] + 1].isdigit()
                ):
                    span["end"] += 1
                    while span["end"] < len(text) and text[span["end"]].isdigit():
                        span["end"] += 1
                tail = text[span["start"] : span["end"]]
                marker = re.search(r"[一-鿿぀-ヿ]\s+(?:EP\d{1,3}|第\d{1,3}[集话])$", tail, re.IGNORECASE)
                if marker and not tail[: marker.start() + 1].endswith(("章", "篇", "部")):
                    span["end"] = span["start"] + marker.start() + 1
                    while span["end"] > span["start"] and text[span["end"] - 1] in " -":
                        span["end"] -= 1
            if span["field"] == "EPISODE":
                fragment = text[span["start"] : span["end"]]
                if fragment.isdigit():
                    # tokenizer 可能把 1158 拆成 11 + 58，模型只标到前半段
                    start = span["start"]
                    while start > 0 and text[start - 1].isdigit():
                        start -= 1
                    cursor = span["end"]
                    while cursor < len(text) and text[cursor].isdigit():
                        cursor += 1
                    suffix = text[cursor : cursor + 4].lower()
                    if not re.match(r"(?:p|i|k|khz|fps|bit)(?![a-z])", suffix):
                        span["start"] = start
                        span["end"] = cursor
            if span["field"] == "SEASON" and text[span["start"] : span["end"]].strip().upper().startswith("S"):
                # S2 → S2026（模型只标到第一位数字）
                cursor = span["end"]
                while cursor < len(text) and text[cursor].isdigit():
                    cursor += 1
                span["end"] = cursor
            if span["field"] == "RELEASE_GROUP":
                if span["start"] == 0 and not any(
                    span["start"] >= a and span["end"] <= b
                    for a, b in BRACKET_SEGMENT_RE and [(m.start(), m.end()) for m in BRACKET_SEGMENT_RE.finditer(text)]
                ):
                    continue
                # 组名可能被 @ 截断（SPM@HDSky / DramaS@ADWeb）
                begin = span["start"]
                while begin > 0 and text[begin - 1].isalnum():
                    begin -= 1
                span["start"] = begin
                cursor = span["end"]
                while cursor < len(text) and text[cursor].isalnum():
                    cursor += 1
                while cursor < len(text) and text[cursor] == "@":
                    cursor += 1
                    while cursor < len(text) and (text[cursor].isalnum() or text[cursor] in "._-"):
                        cursor += 1
                span["end"] = cursor
            while span["start"] < span["end"] and text[span["start"]].isspace():
                span["start"] += 1
            while span["end"] > span["start"] and text[span["end"] - 1].isspace():
                span["end"] -= 1
            if span["end"] <= span["start"]:
                continue
            span["text"] = text[span["start"] : span["end"]]
            span["confidence"] = round(float(span["confidence"]), 4)
            processed.append(span)
        pipe_at = text.find("|")
        if pipe_at > 0:
            processed = [span for span in processed if not (span["field"] == "TITLE" and span["start"] > pipe_at)]
        bracket_spans = [(m.start(), m.end()) for m in BRACKET_SEGMENT_RE.finditer(text)]
        processed = [
            span
            for span in processed
            if not (
                span["field"] == "YEAR"
                and any(span["start"] >= start and span["end"] <= end for start, end in bracket_spans)
            )
        ]
        spans = processed

        title_ranges = [(s["start"], s["end"]) for s in spans if s["field"] == "TITLE"]
        for field, regexes in (("SEASON", SEASON_RES), ("EPISODE", EPISODE_RES)):
            if any(s["field"] == field for s in spans):
                continue
            for regex in regexes:
                match = regex.search(text)
                if not match:
                    continue
                if any(match.start() < end and match.end() > start for start, end in title_ranges):
                    continue
                if any(
                    match.start() >= br_start and match.end() <= br_end
                    for br_start, br_end in [(m.start(), m.end()) for m in BRACKET_SEGMENT_RE.finditer(text)]
                ):
                    continue
                spans.append(
                    {
                        "field": field,
                        "start": match.start(),
                        "end": match.end(),
                        "confidence": 1.0,
                        "text": text[match.start() : match.end()],
                    }
                )
                break
        bracket_ranges = [(m.start(), m.end(), m.group(1).strip()) for m in BRACKET_SEGMENT_RE.finditer(text)]
        PROGRAM_TAG_RE = re.compile(r"日剧|日劇|新番|月番|番剧|番劇|\d{4}.*(?:秋|夏|春|冬)")
        for br_start, br_end, content in bracket_ranges:
            if PROGRAM_TAG_RE.search(content):
                spans = [
                    span
                    for span in spans
                    if not (span["field"] == "RELEASE_GROUP" and span["start"] >= br_start and span["end"] <= br_end)
                ]
                continue
            if REGION_CONTENT_RE.match(content):
                spans = [
                    span
                    for span in spans
                    if not (span["field"] == "RELEASE_GROUP" and span["start"] >= br_start and span["end"] <= br_end)
                ]
                continue
            if GROUP_CONTENT_RE.search(content):
                known = re.search(
                    r"自壓|自压|自製|AI-Raws|Bikko@U2|Phazon@ACM|Lupin the Nerd@Nyaa|AnimeS@ADWeb|DramaS@ADWeb", content
                )
                desired_text = known.group(0) if known else content.strip()
                desired_start = br_start + known.start() if known else br_start
                desired_end = br_start + known.end() if known else br_end
                existing = [
                    span
                    for span in spans
                    if span["field"] == "RELEASE_GROUP" and span["start"] >= br_start and span["end"] <= br_end
                ]
                spans = [
                    span
                    for span in spans
                    if span not in existing
                    and not (span["field"] == "TITLE" and span["start"] >= br_start and span["end"] <= br_end)
                ]
                spans.append(
                    {
                        "field": "RELEASE_GROUP",
                        "start": desired_start,
                        "end": desired_end,
                        "confidence": 1.0,
                        "text": desired_text,
                    }
                )
                continue
            match = BRACKET_GROUP_RE.search(content)
            if not match:
                continue
            desired_text = content[match.start() : match.end()]
            existing = [
                span
                for span in spans
                if span["field"] == "RELEASE_GROUP" and span["start"] >= br_start and span["end"] <= br_end
            ]
            spans = [
                span
                for span in spans
                if span not in existing
                and not (span["field"] == "TITLE" and span["start"] >= br_start and span["end"] <= br_end)
            ]
            if any(span["text"] == desired_text for span in existing):
                continue
            spans.append(
                {
                    "field": "RELEASE_GROUP",
                    "start": br_start + match.start(),
                    "end": br_start + match.end(),
                    "confidence": 1.0,
                    "text": desired_text,
                }
            )
        if not any(s["field"] == "RELEASE_GROUP" for s in spans) and bracket_ranges:
            candidates = [
                (start, end, content) for start, end, content in bracket_ranges if not META_CONTENT_RE.search(content)
            ]
            if not candidates:
                candidates = []
            first_start, first_end, first_content = candidates[0] if candidates else (-1, -1, "")
            if (
                first_content
                and not META_CONTENT_RE.search(first_content)
                and (re.fullmatch(r"[A-Za-z0-9_.\-]{1,20}", first_content) or GROUP_CONTENT_RE.search(first_content))
            ):
                spans.append(
                    {
                        "field": "RELEASE_GROUP",
                        "start": first_start,
                        "end": first_end,
                        "confidence": 1.0,
                        "text": first_content,
                    }
                )
        if not any(s["field"] == "RELEASE_GROUP" for s in spans):
            title_candidates = set(_bracket_title_variants(text)[0])
            for start, end, content in bracket_ranges:
                if content in title_candidates:
                    continue
                match = BRACKET_GROUP_RE.search(content)
                if match:
                    spans.append(
                        {
                            "field": "RELEASE_GROUP",
                            "start": start + match.start(),
                            "end": start + match.end(),
                            "confidence": 1.0,
                            "text": content[match.start() : match.end()],
                        }
                    )
                    break
        if not any(s["field"] == "SEASON" for s in spans):
            for start, end, content in bracket_ranges:
                match = re.search(r"S(\d{1,2})\s*-\s*S(\d{1,2})", content)
                if match:
                    spans.append(
                        {
                            "field": "SEASON",
                            "start": start + match.start(),
                            "end": start + match.end(),
                            "confidence": 1.0,
                            "text": content[match.start() : match.end()],
                        }
                    )
                    break
        if not any(s["field"] == "EPISODE" for s in spans):
            for start, end, content in bracket_ranges:
                match = re.match(r"(?:TV|WEB)\s+(\d{1,3})\s*-\s*(\d{1,3})", content, re.IGNORECASE)
                if match:
                    spans.append(
                        {
                            "field": "EPISODE",
                            "start": start + match.start(1),
                            "end": start + match.end(2),
                            "confidence": 1.0,
                            "text": content[match.start(1) : match.end(2)],
                        }
                    )
                    break
        spans = [
            span
            for span in spans
            if not (
                span["field"] == "RELEASE_GROUP"
                and re.fullmatch(r"(?i)episode|movie|season|part|complete|special|ova|sp", span["text"].strip())
            )
            and not (span["field"] == "EPISODE" and re.fullmatch(r"(?:19|20)\d{2}", span["text"].strip()))
            and not (
                span["field"] == "EPISODE"
                and re.fullmatch(r"\d{1,4}", span["text"].strip())
                and re.match(r"\s*(?:Bit|bit|fps|FPS|p|i|k|K)", text[span["end"] :])
            )
        ]
        if not any(s["field"] == "YEAR" for s in spans):
            for start, end, content in bracket_ranges:
                range_match = re.fullmatch(r"((?:19|20)\d{2})\s*-\s*(?:19|20)\d{2}", content)
                if range_match:
                    spans.append(
                        {
                            "field": "YEAR",
                            "start": start + range_match.start(1),
                            "end": start + range_match.end(1),
                            "confidence": 1.0,
                            "text": range_match.group(1),
                        }
                    )
                    break
                if re.fullmatch(r"(?:19|20)\d{2}", content):
                    spans.append(
                        {
                            "field": "YEAR",
                            "start": start,
                            "end": end,
                            "confidence": 1.0,
                            "text": content,
                        }
                    )
                    break
        if not any(s["field"] == "EPISODE" for s in spans):
            for start, end, content in bracket_ranges:
                if re.fullmatch(r"(?:19|20)\d{2}", content):
                    continue
                if re.match(r"(?i)Vol\.|DISC|BD-BOX|BDx", content):
                    continue
                match = re.fullmatch(r"(\d{1,4})(?:\s*-\s*(\d{1,4}))?(?:\s*Fin)?", content)
                if match:
                    spans.append(
                        {
                            "field": "EPISODE",
                            "start": start + match.start(1),
                            "end": start + match.end(2 if match.group(2) else 1),
                            "confidence": 1.0,
                            "text": content[match.start(1) : match.end(2 if match.group(2) else 1)],
                        }
                    )
                    break
        episode_boxes = sorted([(span["start"], span["end"]) for span in spans if span["field"] == "EPISODE"])
        if episode_boxes:
            spans = [
                span
                for span in spans
                if not (
                    span["field"] == "EPISODE"
                    and any(
                        span["start"] >= a and span["end"] <= b and (span["start"], span["end"]) != (a, b)
                        for a, b in episode_boxes
                    )
                )
            ]
        ordered = sorted(spans, key=lambda item: item["start"])
        merged_spans = []
        for index, span in enumerate(ordered):
            if (
                merged_spans
                and span["field"] == "EPISODE"
                and merged_spans[-1]["field"] == "EPISODE"
                and (
                    text[merged_spans[-1]["end"] : span["start"]].strip() in {"", "-", "–", "—", "~"}
                    or merged_spans[-1]["text"].strip() in {"-", "–", "—", "~"}
                )
            ):
                merged_spans[-1]["end"] = span["end"]
                merged_spans[-1]["text"] = text[merged_spans[-1]["start"] : span["end"]]
                continue
            merged_spans.append(span)
        spans = merged_spans
        if not any(span["field"] == "RELEASE_GROUP" for span in spans) and bracket_ranges:
            for start, end, content in reversed(bracket_ranges):
                if (
                    re.fullmatch(r"[A-Za-z0-9_.\-]{1,15}", content)
                    and not META_CONTENT_RE.search(content)
                    and not REGION_CONTENT_RE.match(content)
                ):
                    spans.append(
                        {
                            "field": "RELEASE_GROUP",
                            "start": start,
                            "end": end,
                            "confidence": 1.0,
                            "text": content,
                        }
                    )
                    break
        if not any(span["field"] == "RELEASE_GROUP" for span in spans):
            for match in re.finditer(r"-(?P<g>[A-Za-z][A-Za-z0-9_.@]{1,20})(?=\s|$)", text):
                candidate = match.group("g")
                if candidate.lower() in {"aac", "ac3", "ddp", "flac", "mp3", "truehd", "atmos", "dts"}:
                    continue
                if any(
                    match.start() < b and match.end() > a
                    for a, b in [(m.start(), m.end()) for m in BRACKET_SEGMENT_RE.finditer(text)]
                ):
                    continue
                spans.append(
                    {
                        "field": "RELEASE_GROUP",
                        "start": match.start("g"),
                        "end": match.end("g"),
                        "confidence": 1.0,
                        "text": candidate,
                    }
                )
                break

        # 组名不应落在片名内部
        title_boxes = [(span["start"], span["end"]) for span in spans if span["field"] == "TITLE"]
        spans = [
            span
            for span in spans
            if not (
                span["field"] == "RELEASE_GROUP"
                and any(span["start"] >= a and span["end"] <= b for a, b in title_boxes)
            )
        ]
        spans = [
            span
            for span in spans
            if not (
                span["field"] == "RELEASE_GROUP"
                and span["text"].strip().casefold() in {"album", "single", "ep", "ost", "drama", "live"}
            )
        ]
        if not any(span["field"] == "RELEASE_GROUP" for span in spans):
            for br_start, br_end, content in bracket_ranges:
                match = BRACKET_GROUP_RE.search(content)
                if match:
                    spans.append(
                        {
                            "field": "RELEASE_GROUP",
                            "start": br_start + match.start(),
                            "end": br_start + match.end(),
                            "confidence": 1.0,
                            "text": content[match.start() : match.end()],
                        }
                    )
                    break
        group_texts = {span["text"] for span in spans if span["field"] == "RELEASE_GROUP"}
        for br_start, br_end, content in bracket_ranges:
            if content in group_texts:
                spans = [
                    span
                    for span in spans
                    if not (span["field"] == "TITLE" and span["start"] >= br_start and span["end"] <= br_end)
                ]
        spans.sort(key=lambda item: item["start"])
        return spans

    @staticmethod
    def _postprocess(spans: list[dict], text: str) -> list[dict]:
        """合并被切碎的 TITLE，并把片尾年份从 TITLE 中拆出."""
        marker_positions = sorted(
            {m.start() for regex in [*SEASON_RES, *EPISODE_RES, TECH_TOKENS_RE, YEAR_RE] for m in regex.finditer(text)}
        )
        for span in spans:
            if span["field"] != "TITLE":
                continue
            next_marker = next((pos for pos in marker_positions if pos >= span["end"]), len(text))
            gap = text[span["end"] : next_marker]
            if re.fullmatch(r"(?:\s+[a-z]{1,3}){1,2}\s*|\s+\d{1,2}\s*", gap) and not any(ch in gap for ch in "/|[]"):
                span["end"] += len(gap.rstrip())

        tech_regions = [(m.start(), m.end()) for m in TECH_TOKENS_RE.finditer(text)]
        marker_positions = [m.start() for regex in [*SEASON_RES, *EPISODE_RES] for m in regex.finditer(text)]
        marker_positions += [m.start() for m in YEAR_RE.finditer(text)]
        first_marker = min(marker_positions) if marker_positions else len(text)
        filtered = []
        for span in spans:
            if span["field"] == "TITLE":
                start, end = span["start"], span["end"]
                fragment = text[start:end].strip()
                stripped = fragment.strip(" .-_")
                if TECH_FRAGMENT_RE.match(stripped) and not (stripped.isdigit() and len(stripped) == 1):
                    continue
                if any(start >= region_start and end <= region_end for region_start, region_end in tech_regions):
                    continue
                # 季/集/年份之后的英文描述词（Program/Broadcast/Planning/Plus/V2 等）不属于片名
                if start >= first_marker and re.fullmatch(r"[A-Za-z][A-Za-z0-9 .+\-]{0,20}", fragment):
                    continue
                if re.search(r"\bAKA\s*$", text[max(0, start - 8) : start], re.IGNORECASE):
                    continue
                # TITLE 中混入的季号后缀（如 "H!6 S2"）裁剪掉
                raw_fragment = text[start:end]
                lead = len(raw_fragment) - len(raw_fragment.lstrip())
                season_suffix = re.match(r"^(.*?)\s+S\d{4,}(?:E\d{1,3})?\s*$", raw_fragment.lstrip())
                if season_suffix and season_suffix.group(1).strip():
                    end = start + lead + len(season_suffix.group(1).rstrip())
                    span = {**span, "end": end}
            filtered.append(span)
        spans = filtered

        merged: list[dict] = []
        marker_intervals = []
        for regex in [*SEASON_RES, *EPISODE_RES, TECH_TOKENS_RE, YEAR_RE]:
            marker_intervals += [(m.start(), m.end()) for m in regex.finditer(text)]

        def _can_merge(left: dict, right: dict) -> bool:
            gap_start, gap_end = left["end"], right["start"]
            gap = text[gap_start:gap_end]
            if any(ch in gap for ch in "/|[]【】") or re.search(r"\bAKA\b", gap, re.IGNORECASE):
                return False
            return not any(a < gap_end and b > gap_start for a, b in marker_intervals)

        for span in spans:
            if merged and span["field"] == "TITLE" and merged[-1]["field"] == "TITLE" and _can_merge(merged[-1], span):
                merged[-1]["end"] = span["end"]
                merged[-1]["confidence"] = min(merged[-1]["confidence"], span["confidence"])
                continue
            merged.append(span)

        has_year = any(span["field"] == "YEAR" for span in merged)
        result: list[dict] = []
        for span in merged:
            if span["field"] == "TITLE" and not has_year:
                match = re.search(r"\b((?:19|20)\d{2})\b", text[span["start"] : span["end"]])
                if match:
                    title_end = span["start"] + match.start()
                    while title_end > span["start"] and text[title_end - 1] in " ._-":
                        title_end -= 1
                    if text[span["start"] : title_end].strip(" ._-"):
                        year_start = span["start"] + match.start(1)
                        year_end = span["start"] + match.end(1)
                        result.append({**span, "end": title_end})
                        result.append(
                            {
                                "field": "YEAR",
                                "start": year_start,
                                "end": year_end,
                                "confidence": span["confidence"],
                            }
                        )
                        continue
            result.append(span)
        result.sort(key=lambda item: item["start"])
        return result

    def parse(self, raw_title: str) -> dict:
        spans = self.predict_spans(raw_title)
        title_variants = []
        recovered_year = None
        for span in spans:
            if span["field"] != "TITLE":
                continue
            protected_title = re.sub(r"(?<=\d)\s*/\s*(?=\d)", "\x02", span["text"])
            for part in re.split(r"\s*/\s*", protected_title):
                part, year_in_title = _normalize_variant(part.replace("\x02", "/"))
                recovered_year = recovered_year or year_in_title
                if not part:
                    continue
                script = _script(part)
                language = {"Hans": "zh-Hans", "Hant": "zh-Hant", "Kana": "ja"}.get(script)
                kind = "localized" if script in {"Hans", "Hant", "Kana"} else "original"
                if script == "Latn" and _looks_romaji(part):
                    language, kind = "ja-Latn", "romanized"
                title_variants.append({"text": part, "language": language, "script": script, "kind": kind})

        def first(field: str) -> dict | None:
            return next((s for s in spans if s["field"] == field), None)

        # 点分隔标题：模型切碎或漏抽时按规则回退（设计文档中的 regex fallback）
        fallback_used = False

        year_span = first("YEAR")
        year = recovered_year
        if year_span:
            match = re.search(r"(?:19|20)\d{2}", year_span["text"])
            if match:
                year = int(match.group())
        seasons = [n for s in spans if s["field"] == "SEASON" for n in _seasons(s["text"])]
        episode_ranges = [r for s in spans if s["field"] == "EPISODE" for r in _episode_ranges(s["text"])]
        if episode_ranges and len(episode_ranges) > 1 and all(r["start"] == r["end"] for r in episode_ranges):
            first_no, last_no = episode_ranges[0]["start"], episode_ranges[-1]["start"]
            raw_span = re.search(
                rf"(?<!\d)0?{first_no}\s*-\s*0?{last_no}(?!\d)",
                raw_title,
            )
            if raw_span:
                episode_ranges = [{"start": first_no, "end": last_no}]
        raw_range = re.search(r"\bEP(\d{1,3})\s*-\s*EP?(\d{1,3})\b", raw_title, re.IGNORECASE)
        if raw_range:
            episode_ranges = [{"start": int(raw_range.group(1)), "end": int(raw_range.group(2))}]
        group_span = first("RELEASE_GROUP")
        release_group = group_span["text"].strip("[]-") if group_span else None

        tech = {}
        for field, pattern in TECH_PATTERNS.items():
            match = pattern.search(raw_title)
            tech[field] = match.group(0) if match else None
        subtitle_languages = sorted(
            {value for key, value in SUBTITLE_MAP.items() if re.search(rf"\b{key}\b", raw_title)}
        )

        if any(r["end"] > r["start"] for r in episode_ranges):
            pack_type = "multi_episode"
        elif episode_ranges:
            pack_type = "single_episode"
        elif seasons:
            pack_type = "season_pack" if len(seasons) == 1 else "series_pack"
        else:
            pack_type = "movie" if re.search(r"剧场版|映画|theatrical", raw_title, re.I) else "unknown"

        media_type_hint = "unknown"
        if seasons or episode_ranges:
            media_type_hint = "tv"
        elif re.search(r"剧场版|映画|theatrical", raw_title, re.I):
            media_type_hint = "movie"
        media_subtype = None
        subtype = re.search(r"\b(OVA|OAD|SP)\b|剧场版|特别篇", raw_title, re.I)
        if subtype:
            media_subtype = subtype.group(0)

        field_meta = {}
        for span in spans:
            field_meta[span["field"].lower()] = {
                "confidence": span["confidence"],
                "source": "model",
                "evidence": span["text"],
            }
        for field in TECH_PATTERNS:
            if tech[field]:
                field_meta[field] = {"confidence": 1.0, "source": "regex", "evidence": tech[field]}

        warnings = [] if title_variants else ["未抽取到片名，可能需要人工确认"]

        # 方括号结构回退：字幕组/音乐发布常用 [中文][English][日文][规格] 结构
        bracket_applied = False
        bracket_variants, music_like = _bracket_title_variants(raw_title)
        if self.enable_fallbacks and bracket_variants and (music_like or _bracket_only_prefix(raw_title)):
            predicted_texts = [_normalize_variant(v["text"])[0].casefold() for v in title_variants]
            bracket_norm = [_normalize_variant(value)[0].casefold() for value in bracket_variants]
            covered = sum(1 for value in bracket_norm if value in set(predicted_texts))
            truncated = any(
                bracket.startswith(predicted) and len(bracket) > len(predicted)
                for bracket in bracket_norm
                for predicted in predicted_texts
                if predicted
            )
            if music_like or not title_variants or truncated or covered == 0:
                expanded = (
                    bracket_variants
                    if music_like
                    else [part for value in bracket_variants for part in _split_variants(value)]
                )
                title_variants = [_variant(value) for value in expanded]
                field_meta["title_variants"] = {
                    "confidence": 1.0,
                    "source": "regex",
                    "evidence": " / ".join(bracket_variants),
                }
                warnings.append("方括号标题结构回退")
                fallback_used = True
                bracket_applied = True

        slash_applied = False
        slash_variants = _slash_variants(raw_title) if self.enable_fallbacks else []
        if slash_variants and not bracket_applied:
            predicted_norm = {_normalize_variant(v["text"])[0].casefold() for v in title_variants}
            covered = sum(1 for value in slash_variants if _normalize_variant(value)[0].casefold() in predicted_norm)
            if not title_variants or covered == 0:
                title_variants = [_variant(value) for value in slash_variants]
                field_meta["title_variants"] = {
                    "confidence": 1.0,
                    "source": "regex",
                    "evidence": " / ".join(slash_variants),
                }
                warnings.append("多语言片名回退")
                fallback_used = True
                slash_applied = True

        if not title_variants:
            leading_fallback = _leading_title_text(raw_title)
            if leading_fallback:
                title_variants = [_variant(leading_fallback)]
                warnings.append("未抽取到片名，使用规则回退")
                fallback_used = True

        leading = _leading_title_text(raw_title)
        if (
            self.enable_fallbacks
            and not bracket_applied
            and not slash_applied
            and leading
            and "." in leading
            and " " not in leading
        ):
            expected, year_in_leading = _normalize_variant(leading)
            predicted_text = " ".join(v["text"] for v in title_variants)
            if expected and predicted_text != expected:
                title_variants = [_variant(expected)]
                fallback_used = True
                field_meta["title_variants"] = {"confidence": 1.0, "source": "regex", "evidence": leading}
                warnings.append("点分隔标题使用规则回退")
            if year is None:
                year = year_in_leading
            if year is None:
                year_match = re.search(r"(?:19|20)\d{2}", raw_title[len(leading) :])
                if year_match:
                    year = int(year_match.group())

        def _extend_script(value: str, raw: str) -> str:
            position = raw.find(value)
            if position < 0:
                return value
            end = position + len(value)
            while end < len(raw) and re.match(r"[가-힯]", raw[end]):
                end += 1
            return raw[position:end]

        year_from_variant = None
        seasons_from_variant: list[int] = []

        def _split_trailing_meta(value: str) -> str:
            nonlocal year_from_variant, seasons_from_variant
            match = re.search(
                r"\s*[\(（]((?:19|20)\d{2})[\)）]\s*(第\s*\d{1,2}(?:\s*\+\s*\d{1,2})?\s*季)?\s*$",
                value,
            )
            if not match or len(value) > 80:
                return value
            year_from_variant = year_from_variant or int(match.group(1))
            if match.group(2):
                seasons_from_variant = [int(n) for n in re.findall(r"\d+", match.group(2))]
            return value[: match.start()].strip(" -_")

        cleaned = []
        for variant in title_variants:
            text_value = _split_trailing_meta(_extend_script(_strip_aka(variant["text"]), raw_title))
            if not text_value:
                continue
            if re.fullmatch(r"(?:日剧|日劇|新番|月番|番剧|番劇|网络日剧|網絡日劇)", text_value.strip()):
                continue
            if len(text_value.strip()) == 1 and re.fullmatch(r"[一-鿿぀-ヿ]", text_value.strip()):
                continue
            stripped = text_value.strip()
            tech_like = META_CONTENT_RE.fullmatch(stripped) or (
                len(stripped) <= 12 and META_CONTENT_RE.search(stripped)
            )
            if not tech_like or re.search(r"[一-鿿぀-ヿ]", stripped):
                cleaned.append(_variant(text_value) if text_value != variant["text"] else variant)
        if ENABLE_ALIAS_EXPANSION:
            expanded = []
            for variant in cleaned:
                for text_value in _expand_variant_text(variant["text"]):
                    expanded.append(_variant(text_value))
            existing = {_normalize_variant(v["text"])[0].casefold() for v in expanded}
            for alias in _raw_alias_variants(raw_title) if ENABLE_RAW_ALIASES else []:
                normalized_alias = _normalize_variant(alias)[0].casefold()
                if normalized_alias and normalized_alias not in existing:
                    expanded.append(_variant(alias))
                    existing.add(normalized_alias)
            cleaned = expanded
        normalized_all = [_normalize_variant(v["text"])[0].casefold() for v in cleaned]
        title_variants = [
            variant
            for index, variant in enumerate(cleaned)
            if not any(normalized_all[index] != other and normalized_all[index] in other for other in normalized_all)
        ]

        # 回退后的最终变体再做一次“尾部 (年份)+第N季”拆分
        final_variants = []
        for variant in title_variants:
            value = _split_trailing_meta(variant["text"])
            if value:
                final_variants.append(_variant(value))
        title_variants = final_variants
        if year is None and year_from_variant is not None:
            year = year_from_variant
        if seasons_from_variant:
            seasons = sorted(set(seasons) | set(seasons_from_variant))
        if year is None:
            title_ranges = [(s["start"], s["end"]) for s in spans if s["field"] == "TITLE"]
            bracket_ranges = [(m.start(), m.end()) for m in BRACKET_SEGMENT_RE.finditer(raw_title)]
            for match in YEAR_RE.finditer(raw_title):
                if any(match.start() < end and match.end() > start for start, end in title_ranges):
                    continue
                if any(match.start() >= start and match.end() <= end for start, end in bracket_ranges):
                    continue
                if re.search(r"\d{3,4}x\d{3,4}", raw_title[max(0, match.start() - 6) : match.end() + 6]):
                    continue
                year = int(match.group())
                break
        return {
            "raw_title": raw_title,
            "title_variants": title_variants,
            "display_title": None,
            "year": year,
            "media_type_hint": media_type_hint,
            "media_type_source": "title_episode_hint" if media_type_hint == "tv" else "title_keyword",
            "media_type_evidence": [s["text"] for s in spans if s["field"] in {"SEASON", "EPISODE"}],
            "media_subtype": media_subtype,
            "seasons": sorted(set(seasons)),
            "episode_ranges": episode_ranges,
            "pack_type": pack_type,
            "resolution": tech["resolution"],
            "platform": tech["platform"],
            "source": tech["source"],
            "video_codec": tech["video_codec"],
            "audio_codec": tech["audio_codec"],
            "subtitle_languages": subtitle_languages,
            "container": tech["container"],
            "release_group": release_group,
            "field_meta": field_meta,
            "parser": {
                "name": "hybrid-title-parser",
                "model_version": self.model_version,
                "mode": "auto",
                "fallback_used": fallback_used,
            },
            "warnings": warnings,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Parse a seed title")
    parser.add_argument("title")
    parser.add_argument("--model-dir", default="artifacts/v0.1.0/model")
    parser.add_argument("--max-length", type=int, default=160)
    args = parser.parse_args()
    result = TitleParser(args.model_dir, max_length=args.max_length).parse(args.title)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
