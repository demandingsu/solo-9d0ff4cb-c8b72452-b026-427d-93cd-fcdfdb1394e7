"""增量 PNG 解析器。

只接受非隔行、8 位灰度 PNG，且全图仅允许出现 IHDR、IDAT、IEND 三种块。

关键特性：IDAT 的数据字节一到达就送入 zlib 解压器，凑齐一条扫描行后
立刻完成反过滤并以事件形式抛出；块 CRC 的 4 个字节到齐之前不会阻塞像素
行的产出。这样上传在“当前数据块校验值尚未到达”处暂停时，已到齐的像素
行依然可以被展示。
"""

from __future__ import annotations

import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ALLOWED_CHUNKS = (b"IHDR", b"IDAT", b"IEND")


class PNGError(Exception):
    """所有解析错误的基类，category 供界面与测试稳定识别。"""

    category = "parse_error"

    def __init__(self, message: str, category: str | None = None):
        super().__init__(message)
        if category is not None:
            self.category = category


class BadMagic(PNGError):
    category = "bad_magic"


class IllegalChunk(PNGError):
    category = "illegal_chunk"


class CRCMismatch(PNGError):
    category = "crc_failed"


class Truncated(PNGError):
    category = "truncated"


class UnsupportedImage(PNGError):
    category = "unsupported"


class DecodeError(PNGError):
    category = "decode_error"


def paeth(a: int, b: int, c: int) -> int:
    """PNG 规范的 Paeth 预测函数。"""
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


class StreamingPNGParser:
    """字节流状态机：feed() 可多次喂入任意大小的字节片段。"""

    _SIG = 0      # 等待 8 字节魔数
    _HEADER = 1   # 等待块长度+类型（8 字节）
    _DATA = 2     # 正在消费块数据
    _CRC = 3      # 等待块 CRC（4 字节）

    def __init__(self, on_event=None, max_bytes: int = 64 * 1024 * 1024):
        self._on_event = on_event or (lambda _ev: None)
        self.max_bytes = max_bytes

        self._buf = bytearray()
        self._state = self._SIG
        self._total = 0

        self.width: int | None = None
        self.height: int | None = None
        self.bit_depth: int | None = None
        self.color_type: int | None = None
        self.interlace: int | None = None

        self._chunk_type: bytes | None = None
        self._chunk_remaining = 0
        self._running_crc = 0
        self._chunk_data = bytearray()  # 非流式块（IHDR）需要整块到齐

        self._seen_ihdr = False
        self._seen_iend = False
        self._idat_seen = False

        self._decomp: zlib.decompressobj | None = None
        self._pending = bytearray()   # 已解压、尚未凑成整行的字节
        self._prev_row = b""          # 上一条重建后的扫描行（Up/Average/Paeth 用）
        self._row_index = 0
        self._stride = 0              # 每条扫描行的压缩后长度 = 1 过滤字节 + 宽度

        self.finished = False

    # ------------------------------------------------------------------ #
    # 对外入口
    # ------------------------------------------------------------------ #
    def feed(self, data: bytes) -> None:
        if self.finished:
            raise IllegalChunk("IEND 之后不允许再有数据")
        if not data:
            return
        self._total += len(data)
        if self._total > self.max_bytes:
            raise IllegalChunk("文件超过允许的最大体积")
        self._buf.extend(data)

        while True:
            if self._state == self._SIG:
                if len(self._buf) < 8:
                    return
                sig = bytes(self._buf[:8])
                if sig != PNG_SIGNATURE:
                    raise BadMagic("PNG 魔数错误，收到的不是 PNG 文件")
                del self._buf[:8]
                self._state = self._HEADER

            elif self._state == self._HEADER:
                if len(self._buf) < 8:
                    return
                length = struct.unpack(">I", self._buf[:4])[0]
                ctype = bytes(self._buf[4:8])
                self._begin_chunk(ctype, length)
                del self._buf[:8]
                self._state = self._DATA

            elif self._state == self._DATA:
                if self._chunk_remaining > len(self._buf):
                    take = len(self._buf)
                    exhausted = False
                else:
                    take = self._chunk_remaining
                    exhausted = True
                if take:
                    chunk_bytes = bytes(self._buf[:take])
                    del self._buf[:take]
                    self._chunk_remaining -= take
                    self._running_crc = zlib.crc32(chunk_bytes, self._running_crc)
                    self._consume_data(chunk_bytes)
                if not exhausted:
                    return
                self._state = self._CRC

            else:  # self._state == self._CRC
                if len(self._buf) < 4:
                    return
                want = struct.unpack(">I", self._buf[:4])[0]
                del self._buf[:4]
                if want != (self._running_crc & 0xFFFFFFFF):
                    raise CRCMismatch(
                        f"{self._chunk_type.decode('ascii', 'replace')} 块校验失败："
                        f"声明值 0x{want:08X}，实际 0x{self._running_crc & 0xFFFFFFFF:08X}"
                    )
                if self._chunk_type == b"IEND":
                    self._seen_iend = True
                self._state = self._HEADER

    def finish(self) -> None:
        """调用方宣布字节流结束，检查截断与解压完整性。"""
        if self.finished:
            return
        if not self._seen_iend:
            if self._state != self._HEADER or self._buf:
                raise Truncated("文件在块数据中途被截断")
            raise Truncated("文件在 IEND 块之前结束，属于截断文件")
        if self._state != self._HEADER or self._buf:
            raise Truncated("IEND 之后仍有不完整数据，文件被截断")

        if self._decomp is not None:
            if not self._decomp.eof:
                raise Truncated("IDAT 中的 zlib 数据流未正常结束，文件被截断")
            if self._decomp.unused_data:
                raise DecodeError("IDAT 中的 zlib 流带有多余字节")
        if self._pending:
            raise Truncated("最后一条扫描行不完整，文件被截断")
        if self._row_index != self.height:
            raise Truncated(
                f"像素行数不完整：仅收到 {self._row_index}/{self.height} 行"
            )
        self.finished = True

    # ------------------------------------------------------------------ #
    # 内部状态处理
    # ------------------------------------------------------------------ #
    def _begin_chunk(self, ctype: bytes, length: int) -> None:
        if ctype not in ALLOWED_CHUNKS:
            name = ctype.decode("ascii", "replace")
            raise IllegalChunk(f"出现不允许的块 {name!r}，本应用仅接受 IHDR/IDAT/IEND")
        if length > self.max_bytes or self._total + length > self.max_bytes:
            raise IllegalChunk(f"{ctype.decode('ascii', 'replace')} 块长度非法：超出上限")

        if ctype == b"IHDR":
            if self._seen_ihdr:
                raise IllegalChunk("IHDR 块只允许出现一次")
            if self._idat_seen:
                raise IllegalChunk("IHDR 必须位于 IDAT 之前")
            if length != 13:
                raise IllegalChunk(f"IHDR 块长度非法：应为 13 字节，实际 {length}")
        elif ctype == b"IDAT":
            if not self._seen_ihdr:
                raise IllegalChunk("IDAT 不允许出现在 IHDR 之前")
            if self._seen_iend:
                raise IllegalChunk("IEND 之后不允许再出现 IDAT")
            self._idat_seen = True
        else:  # IEND
            if not self._idat_seen:
                raise IllegalChunk("IEND 之前缺少 IDAT 图像数据")
            if length != 0:
                raise IllegalChunk(f"IEND 块长度非法：应为 0 字节，实际 {length}")
            if self._seen_iend:
                raise IllegalChunk("IEND 块只允许出现一次")

        self._chunk_type = ctype
        self._chunk_remaining = length
        self._running_crc = zlib.crc32(ctype)
        self._chunk_data = bytearray()

    def _consume_data(self, data: bytes) -> None:
        ctype = self._chunk_type
        if ctype == b"IHDR":
            # IHDR 可能跨多个 feed 分片，攒齐 13 字节再解析
            self._chunk_data.extend(data)
            if self._chunk_remaining == 0:
                self._parse_ihdr(bytes(self._chunk_data))
        elif ctype == b"IDAT":
            if self._decomp is None:
                self._decomp = zlib.decompressobj()
            try:
                inflated = self._decomp.decompress(data)
            except zlib.error as exc:
                raise DecodeError(f"IDAT 解压失败：{exc}") from exc
            if inflated:
                self._pending.extend(inflated)
                self._extract_rows()
        # IEND 数据长度为 0，无需处理

    def _parse_ihdr(self, data: bytes) -> None:
        (width, height, depth, color, compression, filtermethod,
         interlace) = struct.unpack(">IIBBBBB", data)
        if width == 0 or height == 0:
            raise UnsupportedImage("图像宽高必须大于 0")
        if depth != 8:
            raise UnsupportedImage(f"仅支持 8 位灰度图像，收到位深 {depth}")
        if color != 0:
            raise UnsupportedImage(f"仅支持灰度图像（color type 0），收到类型 {color}")
        if compression != 0 or filtermethod != 0:
            raise UnsupportedImage("仅支持 PNG 标准压缩/过滤方法（取值 0）")
        if interlace != 0:
            raise UnsupportedImage("不支持隔行扫描（Adam7）图像，请改用非隔行 PNG")

        self.width, self.height = width, height
        self.bit_depth, self.color_type, self.interlace = depth, color, interlace
        self._stride = width + 1
        self._seen_ihdr = True
        self._on_event({"type": "header", "width": width, "height": height})

    def _extract_rows(self) -> None:
        while len(self._pending) >= self._stride:
            if self._row_index >= self.height:
                raise DecodeError("解压出的扫描行多于 IHDR 声明的高度")
            filter_type = self._pending[0]
            raw = bytes(self._pending[1:self.width + 1])
            row = self._reconstruct(filter_type, raw)
            del self._pending[:self._stride]
            self._prev_row = row
            index = self._row_index
            self._row_index += 1
            self._on_event({"type": "row", "index": index, "data": row})

    def _reconstruct(self, filter_type: int, raw: bytes) -> bytes:
        width = self.width
        prev = self._prev_row
        out = bytearray(width)

        if filter_type == 0:  # None
            out[:] = raw
        elif filter_type == 1:  # Sub
            for i in range(width):
                left = out[i - 1] if i >= 1 else 0
                out[i] = (raw[i] + left) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(width):
                out[i] = (raw[i] + (prev[i] if prev else 0)) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(width):
                left = out[i - 1] if i >= 1 else 0
                up = prev[i] if prev else 0
                out[i] = (raw[i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(width):
                a = out[i - 1] if i >= 1 else 0
                b = prev[i] if prev else 0
                c = prev[i - 1] if (prev and i >= 1) else 0
                out[i] = (raw[i] + paeth(a, b, c)) & 0xFF
        else:
            raise DecodeError(f"未知的 PNG 行过滤类型：{filter_type}")
        return bytes(out)
