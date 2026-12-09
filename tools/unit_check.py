#!/usr/bin/env python3
"""解析器单元自检：像素一致性、CRC 前可出图、各类错误路径。"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.png_parser import (  # noqa: E402
    BadMagic, CRCMismatch, StreamingPNGParser, Truncated,
)

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.normpath(os.path.join(HERE, "..", "samples"))
WIDTH, HEIGHT = 120, 260


def expected_gray(x: int, y: int) -> int:
    base = int(40 + 170 * y / max(HEIGHT - 1, 1))
    stripe = 34 if ((x // 12 + y // 12) % 2 == 0) else 0
    band = 28 if (y // 40) % 2 == 0 else 0
    v = base + stripe - band
    if x < 4 or x >= WIDTH - 4 or y < 4 or y >= HEIGHT - 4:
        v = 255 if (x + y) % 10 < 5 else 0
    if y % 20 == 0 and x < WIDTH // 3:
        v = 255
    return max(0, min(255, v))


def collect(data: bytes, bite: int = 7):
    events = []
    p = StreamingPNGParser(on_event=events.append)
    for i in range(0, len(data), bite):
        p.feed(data[i:i + bite])
    p.finish()
    return p, events


def test_pixel_exact() -> None:
    data = open(os.path.join(SAMPLES, "drawing.png"), "rb").read()
    parser, events = collect(data)
    assert parser.finished
    header = [e for e in events if e["type"] == "header"]
    rows = [e for e in events if e["type"] == "row"]
    assert header == [{"type": "header", "width": WIDTH, "height": HEIGHT}]
    assert len(rows) == HEIGHT
    for y in range(HEIGHT):
        assert rows[y]["index"] == y
        assert len(rows[y]["data"]) == WIDTH
        for x in range(WIDTH):
            assert rows[y]["data"][x] == expected_gray(x, y), (x, y)
    print("[OK] 逐字节喂入后 260 行全部还原，像素与原图逐字节一致")


def test_rows_before_crc() -> None:
    """在某个 IDAT 块的 CRC 只到 2 字节时停喂，已解压行必须已经产出。"""
    data = open(os.path.join(SAMPLES, "drawing.png"), "rb").read()
    # 找第二个 IDAT 块的边界，停在其 CRC 中途
    pos = 8
    idat_ends = []
    while pos < len(data):
        import struct
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        block_end = pos + 8 + length + 4
        if ctype == b"IDAT":
            idat_ends.append(block_end)
        pos = block_end
    stop = idat_ends[1] - 2  # CRC 还差 2 字节
    events = []
    parser = StreamingPNGParser(on_event=events.append)
    parser.feed(data[:stop])
    rows = [e for e in events if e["type"] == "row"]
    assert rows, "CRC 未到齐时应当已有像素行产出"
    for row in rows:  # 已产出的行依然逐字节准确
        y = row["index"]
        for x in range(WIDTH):
            assert row["data"][x] == expected_gray(x, y)
    try:
        parser.finish()
    except Truncated:
        pass
    else:
        raise AssertionError("停在 CRC 中途 finish 应报截断")
    # 续传剩余字节后成功
    parser2 = StreamingPNGParser(on_event=lambda _e: None)
    parser2.feed(data[:stop])
    parser2.feed(data[stop:])
    parser2.finish()
    assert parser2.finished and parser2._row_index == HEIGHT
    print(f"[OK] 停在 IDAT 块 CRC 中途已有 {len(rows)} 行可看，续传后整图通过")


def test_bad_crc() -> None:
    data = open(os.path.join(SAMPLES, "drawing-bad-crc.png"), "rb").read()
    parser = StreamingPNGParser(on_event=lambda _e: None)
    try:
        parser.feed(data)
    except CRCMismatch as exc:
        assert "IEND" in str(exc)
        print("[OK] IEND CRC 损坏被识别为校验失败")
        return
    raise AssertionError("应当抛出 CRCMismatch")


def test_bad_magic() -> None:
    data = open(os.path.join(SAMPLES, "bad-magic.png"), "rb").read()
    parser = StreamingPNGParser(on_event=lambda _e: None)
    try:
        parser.feed(data)
    except BadMagic:
        print("[OK] 魔数损坏被识别")
        return
    raise AssertionError("应当抛出 BadMagic")


def test_truncation_variants() -> None:
    data = open(os.path.join(SAMPLES, "drawing.png"), "rb").read()
    for cut in (8, 40, len(data) - 12, len(data) - 1):
        parser = StreamingPNGParser(on_event=lambda _e: None)
        parser.feed(data[:cut])
        try:
            parser.finish()
        except Truncated:
            continue
        raise AssertionError(f"截断于 {cut} 应报 Truncated")
    print("[OK] 魔数后/块中途/IEND 前等截断位置均报截断")


def test_illegal_chunk() -> None:
    # 手工构造带 tEXt 块的 PNG
    import struct, zlib
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0)
    def chk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(
            ">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    payload = zlib.compress(b"\x00\x00\x00\x00\x00\x00")
    png = (b"\x89PNG\r\n\x1a\n" + chk(b"IHDR", ihdr)
           + chk(b"tEXt", b"k\x00v") + chk(b"IDAT", payload) + chk(b"IEND", b""))
    parser = StreamingPNGParser(on_event=lambda _e: None)
    try:
        parser.feed(png)
    except Exception as exc:
        assert exc.category == "illegal_chunk", exc.category
        print("[OK] 出现 IHDR/IDAT/IEND 之外的块被判非法")
        return
    raise AssertionError("应当报非法块")


if __name__ == "__main__":
    test_pixel_exact()
    test_rows_before_crc()
    test_bad_crc()
    test_bad_magic()
    test_truncation_variants()
    test_illegal_chunk()
    print("全部解析器自检通过")
