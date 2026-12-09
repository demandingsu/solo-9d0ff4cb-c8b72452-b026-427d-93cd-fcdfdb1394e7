#!/usr/bin/env python3
"""生成本地演示样图（仅用标准库），输出到仓库 samples/ 目录。

产物：
  drawing.png           合规非隔行 8 位灰度 PNG，IDAT 拆成 256 字节小块，
                        五种行过滤类型循环使用，方便“停在 CRC 之前”观察。
  drawing-bad-crc.png   与上图同内容，但 IEND 的 CRC 最后一字节被改坏。
  bad-magic.png         魔数首字节被改坏的 PNG。
  seed.png              与 drawing 内容不同的小图，作为初始“上一张归档图”。
"""

from __future__ import annotations

import os
import struct
import zlib

WIDTH = 120
HEIGHT = 260          # 长幅图
IDAT_PART = 256       # 小块 IDAT，制造大量“CRC 尚未到达”的暂停时机
FILTERS = (0, 1, 2, 3, 4)
SEED_WIDTH, SEED_HEIGHT = 72, 96

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.normpath(os.path.join(HERE, "..", "samples"))


def gray_at(x: int, y: int) -> int:
    """设计一张有层次的长幅灰度图：纵向渐变 + 斜纹 + 刻度边框。"""
    base = int(40 + 170 * y / max(HEIGHT - 1, 1))
    stripe = 34 if ((x // 12 + y // 12) % 2 == 0) else 0
    band = 28 if (y // 40) % 2 == 0 else 0
    v = base + stripe - band
    if x < 4 or x >= WIDTH - 4 or y < 4 or y >= HEIGHT - 4:
        v = 255 if (x + y) % 10 < 5 else 0          # 边框刻度
    if y % 20 == 0 and x < WIDTH // 3:              # 横向标尺线
        v = 255
    return max(0, min(255, v))


def raw_rows() -> list[bytes]:
    rows = []
    prev = bytes(WIDTH)
    for y in range(HEIGHT):
        recon = bytes(gray_at(x, y) for x in range(WIDTH))
        ftype = FILTERS[y % len(FILTERS)]
        rows.append(encode_filtered(recon, prev, ftype))
        prev = recon
    return rows


def encode_filtered(recon: bytes, prev: bytes, ftype: int) -> bytes:
    """根据给定过滤类型，把重建行反推为过滤后的扫描行（含 1 字节类型前缀）。"""
    raw = bytearray(WIDTH)
    for i in range(WIDTH):
        x = recon[i]
        a = recon[i - 1] if i >= 1 else 0
        b = prev[i] if prev else 0
        c = prev[i - 1] if (prev and i >= 1) else 0
        if ftype == 0:
            raw[i] = x
        elif ftype == 1:
            raw[i] = (x - a) & 0xFF
        elif ftype == 2:
            raw[i] = (x - b) & 0xFF
        elif ftype == 3:
            raw[i] = (x - ((a + b) >> 1)) & 0xFF
        else:
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
            raw[i] = (x - pr) & 0xFF
    return bytes([ftype]) + bytes(raw)


def chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + ctype
        + data
        + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
    )


def build_png() -> bytes:
    ihdr = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 0, 0, 0, 0)
    payload = zlib.compress(b"".join(raw_rows()), level=6)
    out = bytearray(b"\x89PNG\r\n\x1a\n")
    out += chunk(b"IHDR", ihdr)
    for i in range(0, len(payload), IDAT_PART):
        out += chunk(b"IDAT", payload[i:i + IDAT_PART])
    out += chunk(b"IEND", b"")
    return bytes(out)


def build_seed_png() -> bytes:
    """内容与 drawing.png 明显不同的初始归档图（单 IDAT 块）。"""
    rows = []
    for y in range(SEED_HEIGHT):
        line = bytearray(SEED_WIDTH + 1)
        line[0] = 0  # filter None
        for x in range(SEED_WIDTH):
            line[x + 1] = (x * 3 + y * 2) & 0xFF
        rows.append(bytes(line))
    ihdr = struct.pack(">IIBBBBB", SEED_WIDTH, SEED_HEIGHT, 8, 0, 0, 0, 0)
    payload = zlib.compress(b"".join(rows), level=6)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", payload) + chunk(b"IEND", b""))


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    png = build_png()

    good = os.path.join(OUT_DIR, "drawing.png")
    with open(good, "wb") as f:
        f.write(png)

    # IEND 是最后 12 字节：长度4 + 类型4 + CRC4；翻转 CRC 最后一个字节
    bad_crc = bytearray(png)
    bad_crc[-1] ^= 0xFF
    with open(os.path.join(OUT_DIR, "drawing-bad-crc.png"), "wb") as f:
        f.write(bytes(bad_crc))

    # 魔数首字节破坏
    bad_magic = bytearray(png)
    bad_magic[0] = 0x00
    with open(os.path.join(OUT_DIR, "bad-magic.png"), "wb") as f:
        f.write(bytes(bad_magic))

    # 初始归档种子（与 drawing 内容不同）
    with open(os.path.join(OUT_DIR, "seed.png"), "wb") as f:
        f.write(build_seed_png())

    print(f"已生成样图到 {OUT_DIR}")
    for name in ("drawing.png", "drawing-bad-crc.png", "bad-magic.png", "seed.png"):
        p = os.path.join(OUT_DIR, name)
        print(f"  {name}: {os.path.getsize(p)} 字节")


if __name__ == "__main__":
    main()
