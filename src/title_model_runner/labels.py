"""标签体系与 BIO 解码."""

from __future__ import annotations

LABELS = [
    "O",
    "B-TITLE",
    "I-TITLE",
    "B-YEAR",
    "I-YEAR",
    "B-SEASON",
    "I-SEASON",
    "B-EPISODE",
    "I-EPISODE",
    "B-RELEASE_GROUP",
    "I-RELEASE_GROUP",
]
LABEL2ID = {label: i for i, label in enumerate(LABELS)}
ID2LABEL = {i: label for label, i in LABEL2ID.items()}

FIELDS = ("TITLE", "YEAR", "SEASON", "EPISODE", "RELEASE_GROUP")


def spans_to_bio(length: int, spans: list[tuple[int, int, str]]) -> list[str]:
    """把 [(start, end, FIELD), ...] 转成字符级 BIO 序列."""
    bio = ["O"] * length
    for start, end, field in spans:
        start = max(0, start)
        end = min(length, end)
        for pos in range(start, end):
            bio[pos] = f"{'B' if pos == start else 'I'}-{field}"
    return bio


def decode_bio(labels: list[str]) -> list[tuple[int, int, str]]:
    """把 BIO 序列解码为 [(start, end, FIELD)]；非法 I- 开头自动当作 B- 处理."""
    spans: list[tuple[int, int, str]] = []
    start = -1
    current = ""
    for index, label in enumerate([*labels, "O"]):
        if label.startswith("B-") or label == "O":
            if start >= 0:
                spans.append((start, index, current))
                start = -1
            if label.startswith("B-"):
                start = index
                current = label[2:]
        elif label.startswith("I-"):
            field = label[2:]
            if start < 0:
                start = index
                current = field
            elif field != current:
                spans.append((start, index, current))
                start = index
                current = field
    return spans
