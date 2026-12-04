"""阿里云 dynamicJS data 构建算法（纯 Python 还原，无 VM）。

只还原 data 构建路径，opcode 序列已去调度器，等价实现如下：

  1) u.o = unescape(encodeURIComponent(zlib_b64))
  2) u.n = hex_key（16 字符，按字符码参与运算，不是按十六进制字节）
  3) table = 常量 64 项表
  4) 第一轮 table 置换（key 驱动）：
        t=0
        for o in 0..63:
            t = ((o + t) + table[o] + table[t]) >> 1
            t = (t + key[o % 16].charCodeAt()) & 63
            swap(table[o], table[t])  # o != t 时
  5) 第二轮逐字节变换：
        e = a = 0
        for ch in u.o:
            a = ((e ^ a) + (table[e] ^ table[a])) & 63
            swap(table[e], table[a])  # e != a 时
            m = (ch + e + table[e] - a - table[a]) ^ (table[e] + table[a])
            m = m ^ table[(table[e] + table[a]) & 63]
            out.append(m & 0xFF)
            e = (e + 1) & 63
  6) 最后 btoa(out)：真实返回值为 base64；抓包样本保存的是 btoa 的输入（200 字节原文）。

注：table 的 64 个常量来自 dynamicJS 中同一 data 构建函数的字面量。
"""

from __future__ import annotations

import hashlib
import sys
import urllib.parse

TABLE = [
    32,
    50,
    10,
    51,
    6,
    44,
    37,
    16,
    46,
    11,
    62,
    19,
    43,
    25,
    23,
    30,
    60,
    33,
    53,
    34,
    7,
    26,
    12,
    48,
    5,
    2,
    20,
    4,
    61,
    13,
    47,
    49,
    18,
    29,
    27,
    22,
    1,
    17,
    39,
    56,
    41,
    38,
    55,
    31,
    15,
    58,
    52,
    40,
    8,
    57,
    45,
    35,
    59,
    36,
    42,
    54,
    63,
    3,
    24,
    28,
    14,
    9,
    0,
    21,
]

SAMPLE_ZLIB = (
    "eJx1jT0LwyAURf/Lmx1ijVEDGUrolq1poKPxo0gQitqGEvLfG9CtdDr3cC/vcU4VEYpK"
    "rI1Wpia2skwwO1MuNa3wBmOQahlcTNBu4BW0AAhSoX8VN8Wfxf07hyVmWpcZkwxpdP7YYyZ"
    "ow2tGCG/wjvKj658ewWSCs5/fiiGQ4XFcH063+7xeku3TdF67DvYvIAo8sg=="
)
DATA_SESSION_FACTOR = "3e627e1b4c63f913"
SAMPLE_KEY = DATA_SESSION_FACTOR
EXPECTED_HEX = (
    "251325820d201b05407802137b044d3046e27d6009121747651d236d28b0c7ff"
    "32525a9bf971787f2d1273726cde0e26c142743f24a0ee1d8f9904dbb6e33c34"
    "78402a657a2206703953f75d295932ac3d744803571d58641e2c6b621f6b5de8"
    "46244a491f06372d3b498d2d7f6b4beb367a6d8658b01654e24eb9589cd59fa1"
    "557b7e07110e257070537671118c6752d36e5a252d9903747d662846c91f8a78"
    "7d0156ec1ca52b7a1771665f18561602236d335150fcba2feb706c497e869bfb"
    "45037c0730440a67"
)
# 另外 4 组由原始 vm_fn.js 真机执行得到的 SHA-256（含 key 变化与长度变化）
EXTRA_VECTORS = [
    (SAMPLE_ZLIB, "0123456789abcdef", "20ca6a114b128abe0aafd859952ee30576bebf11f438889b76b4bdcffde732ef"),
    (SAMPLE_ZLIB, "fedcba9876543210", "5b00d676dba4f4d91ffbaaebeb306dcae280c8a555949380e5e470333765bea3"),
    (
        "ubWp0jyFVB3vrvCu/b9m5cEd4OINgRrRz8poe0Zy4jVRTayN37PNZBneDkV4p4dBYGQE"
        "9lMWyEm/CaI9nntBziEq/Nc1oIb4bj3wuWJRVxPPiYJXT6ozW96MZ7umxeVxeBDu04L"
        "lLtjq42areZjb2ITnI+qFpw08b/esOekV3JlLJ6YBPHlEqEk=",
        "a1b2c3d4e5f60718",
        "f044a86189ea43673e38a7bd0af04c099afd8324c3304e7b735e2332932549bb",
    ),
    (
        "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8gISIjJCUmJygpKissLS4vMDEyMzQ1Njc4OTo7PD0+Pw==",
        SAMPLE_KEY,
        "6296bce685bab2011bd9edc2fda41f2f9b5134129655c33796439479446c0d3f",
    ),
]


def _js_utf8_binary(s: str) -> bytes:
    """等价 unescape(encodeURIComponent(s))：UTF-8 百分号编码后逐 %XX 还原为字节。"""
    encoded = urllib.parse.quote(s, safe="~()*!.'-", encoding="utf-8")
    out = bytearray()
    i = 0
    while i < len(encoded):
        c = encoded[i]
        if c == "%":
            out.append(int(encoded[i + 1 : i + 3], 16))
            i += 3
        else:
            out.append(ord(c))
            i += 1
    return bytes(out)


def _permute(table: list[int], hex_key: str) -> None:
    n = len(table)
    mask = n - 1
    klen = len(hex_key)
    o = 0
    t = 0
    while o < n:
        t = ((o + t) + table[o] + table[t]) >> 1
        t = (t + ord(hex_key[o % klen])) & mask
        if o != t:
            table[o], table[t] = table[t], table[o]
        o += 1


def generate_data(zlib_b64: str, hex_key: str) -> bytes:
    """返回 btoa 之前的 200 字节 data（长度等于输入串字符数）。"""
    if not hex_key:
        raise ValueError("hex_key must not be empty")

    data = _js_utf8_binary(zlib_b64)
    table = TABLE.copy()
    _permute(table, hex_key)

    mask = len(table) - 1
    out = bytearray()
    e = 0
    a = 0
    for ch in data:
        a = ((e ^ a) + (table[e] ^ table[a])) & mask
        if e != a:
            table[e], table[a] = table[a], table[e]
        m = (ch + e + table[e] - a - table[a]) ^ (table[e] + table[a])
        m ^= table[(table[e] + table[a]) & mask]
        out.append(m & 0xFF)
        e = (e + 1) & mask
    return bytes(out)


def selftest() -> int:
    failed = 0
    got = generate_data(SAMPLE_ZLIB, SAMPLE_KEY)
    exp = bytes.fromhex(EXPECTED_HEX)
    diff = next((i for i in range(min(len(got), len(exp))) if got[i] != exp[i]), -1)
    ok = got == exp
    print(f"[case0] windowlog 200B equal={ok} len={len(got)} first_diff={diff}")
    print(f"        got   {got[:16].hex()}")
    print(f"        expect{exp[:16].hex()}")
    failed += 0 if ok else 1

    for i, (z, k, digest) in enumerate(EXTRA_VECTORS, 1):
        out = generate_data(z, k)
        actual = hashlib.sha256(out).hexdigest()
        ok = actual == digest
        print(f"[case{i}] key={k} in={len(z)} out={len(out)} sha256_match={ok}")
        failed += 0 if ok else 1

    print("RESULT", "ALL PASS" if failed == 0 else f"{failed} FAILED")
    return 0 if failed == 0 else 1


def _main(argv: list[str]) -> int:
    if "--zlib" in argv:

        def arg(name: str) -> str:
            return argv[argv.index(name) + 1]

        data = generate_data(arg("--zlib"), arg("--key"))
        if "--out" in argv:
            with open(arg("--out"), "wb") as f:
                f.write(data)
            print(f"wrote {len(data)} bytes to {arg('--out')}")
        else:
            print(data.hex())
        return 0
    return selftest()


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
