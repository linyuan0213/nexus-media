"""转移账本键与状态辅助函数."""

from __future__ import annotations

import hashlib
import os

# 账本记录对前端暴露的 ID 偏移量：与旧表自增 ID 命名空间隔离，避免删除/检测时误命中旧表行。
LEDGER_ID_OFFSET = 2_000_000_000


def encode_ledger_id(ledger_id: int | str) -> int:
    """把账本自增 ID 编码成前端可见 ID."""
    return int(ledger_id) + LEDGER_ID_OFFSET


def decode_ledger_id(public_id: int | str | None) -> int | None:
    """解码前端 ID；非账本 ID（旧表/非法值）返回 None."""
    if public_id is None:
        return None
    try:
        value = int(public_id)
    except TypeError, ValueError:
        return None
    if value < LEDGER_ID_OFFSET:
        return None
    return value - LEDGER_ID_OFFSET


def is_ledger_public_id(public_id: int | str | None) -> bool:
    """判断前端 ID 是否来自账本命名空间."""
    return decode_ledger_id(public_id) is not None


def normalize_path(path: str) -> str:
    """统一账本路径格式，避免斜杠/尾部分隔符造成重复记录."""
    return os.path.normpath(str(path or ""))


def ledger_key(*parts: str) -> str:
    """生成稳定短键，规避 MySQL 长路径索引限制."""
    raw = "\x1f".join(str(part or "") for part in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def placement_keys(
    *,
    source_backend: str,
    source_path: str,
    source_filename: str,
    dest_backend: str,
    dest_path: str,
    dest_filename: str,
) -> tuple[str, str, str]:
    """返回 source_key、dest_key、ledger_key."""
    src = ledger_key(source_backend or "local", normalize_path(source_path), source_filename or "")
    dst = ledger_key(dest_backend or "local", normalize_path(dest_path), dest_filename or "")
    return src, dst, ledger_key(src, dst)
