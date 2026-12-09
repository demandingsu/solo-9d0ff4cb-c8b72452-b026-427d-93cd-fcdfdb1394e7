#!/usr/bin/env python3
"""端到端自检：对运行中的服务执行全部规定场景。

用法： python3 -I tools/selfcheck.py [base_url]
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.normpath(os.path.join(HERE, "..", "samples"))
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


def http(method: str, url: str, data: bytes | None = None):
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/octet-stream")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read()
            return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def new_session() -> str:
    status, body = http("POST", f"{BASE}/api/sessions")
    assert status == 200, body
    return json.loads(body)["session_id"]


class SSECollector(threading.Thread):
    """后台收集 SSE 事件，支持暂停/继续场景的实时断言。"""

    def __init__(self, sid: str):
        super().__init__(daemon=True)
        self.sid = sid
        self.events: list[dict] = []
        self._stop = threading.Event()

    def run(self) -> None:
        req = urllib.request.Request(f"{BASE}/api/events?sid={self.sid}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            event_type = None
            for raw in resp:
                if self._stop.is_set():
                    break
                line = raw.decode("utf-8").strip()
                if line.startswith("event:"):
                    event_type = line.split(":", 1)[1].strip()
                elif line.startswith("data:") and event_type:
                    payload = json.loads(line.split(":", 1)[1].strip())
                    payload["_event"] = event_type
                    self.events.append(payload)
                    event_type = None
                    if payload["_event"] in ("complete", "error"):
                        return

    def wait_terminal(self, timeout: float = 15) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.events and self.events[-1]["_event"] in ("complete", "error"):
                return self.events[-1]
            time.sleep(0.05)
        raise AssertionError("SSE 未在超时内收到终态事件")

    def rows(self) -> list[dict]:
        return [e for e in self.events if e["_event"] == "row"]

    def stop(self) -> None:
        self._stop.set()


def upload(sid: str, data: bytes, part: int, pause_at: int | None = None,
           abort_at: int | None = None):
    """分片上传；pause_at 处停手（不发 end），abort_at 处发 abort。"""
    offset = 0
    while offset < len(data):
        size = min(part, len(data) - offset)
        last = offset + size == len(data)
        if pause_at is not None and offset < pause_at <= offset + size:
            return offset  # 停传，保持会话
        if abort_at is not None and offset >= abort_at:
            http("POST", f"{BASE}/api/upload?sid={sid}&abort=1", b"")
            return offset
        status, body = http(
            "POST", f"{BASE}/api/upload?sid={sid}&end={1 if last else 0}",
            data[offset:offset + size],
        )
        if status >= 400:
            return status, body
        offset += size
    return offset


# --------------------------------------------------------------------------- #
def scenario_health_and_archive():
    status, body = http("GET", f"{BASE}/api/health")
    check("健康检查 200", status == 200)
    status, archive_before = http("GET", f"{BASE}/api/archive")
    check("归档图初始可下载", status == 200 and archive_before[:8]
          == b"\x89PNG\r\n\x1a\n")
    return archive_before


def scenario_happy_path(sample: bytes):
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    result = upload(sid, sample, part=64)
    terminal = sse.wait_terminal()
    rows = sse.rows()
    check("完整上传返回 complete", terminal["_event"] == "complete"
          and terminal["rows"] == 260)
    check("SSE 逐行推送共 260 行", len(rows) == 260)
    check("行索引严格递增", [r["index"] for r in rows] == list(range(260)))
    check("每行 120 灰度字节", all(len(__import__("base64").b64decode(r["data"]["b64"]))
          == 120 for r in rows))
    # 像素与原图一致：与样图生成公式逐字节比对（SSE 给的是重建后像素，
    # 不能与压缩流里“过滤后”的扫描行直接比）
    sys.path.insert(0, HERE)
    from unit_check import expected_gray  # noqa: E402
    import base64
    ok = True
    for y in range(260):
        got = base64.b64decode(rows[y]["data"]["b64"])
        want = bytes(expected_gray(x, y) for x in range(120))
        if got != want:
            ok = False
            break
    check("推送像素与原图灰度值逐字节一致", ok)
    sse.stop()
    return sid


def scenario_archive_swapped(original_archive: bytes, sample: bytes):
    # 本质行为：成功上传后归档必须等于刚核验通过的新图，且为合法 PNG。
    # 不依赖“上一张与新图不同”，使自检可在已写过数据的目录上重复运行。
    status, now = http("GET", f"{BASE}/api/archive")
    check("成功后归档图等于刚核验通过的新图", status == 200 and now == sample
          and now[:8] == b"\x89PNG\r\n\x1a\n")
    # 干净首跑时（初始为 seed）额外验证确实发生了换图
    if original_archive != sample:
        check("首跑时归档图与旧归档不同（确已换图）", now != original_archive)


def scenario_pause_resume(sample: bytes):
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    # 停在文件约 1/3 处（必然落在某个 IDAT 块 CRC 之前/之中）
    pause_at = len(sample) // 3
    sent = upload(sid, sample, part=48, pause_at=pause_at)
    time.sleep(0.6)
    rows_while_paused = len(sse.rows())
    check("停传时已有像素行到达且可翻看", rows_while_paused > 0)
    check("停传期间无终态事件", not sse.events
          or sse.events[-1]["_event"] not in ("complete", "error"))
    # 归档图未受影响
    _, archive = http("GET", f"{BASE}/api/archive")
    check("停传期间正式下载仍是上一张归档图", archive == sample)
    # 续传
    status, body = http(
        "POST", f"{BASE}/api/upload?sid={sid}&end=1", sample[sent:])
    check("续传末片 200", status == 200 and json.loads(body).get("committed") is True)
    terminal = sse.wait_terminal()
    check("续传后 complete 且行数齐全",
          terminal["_event"] == "complete" and len(sse.rows()) == 260)
    sse.stop()


def idat_block_ends(png: bytes) -> list[int]:
    """返回每个 IDAT 块（含 4 字节 CRC）的文件结束偏移。"""
    import struct
    pos, ends = 8, []
    while pos < len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        ctype = png[pos + 4:pos + 8]
        end = pos + 8 + length + 4
        if ctype == b"IDAT":
            ends.append(end)
        pos = end
    return ends


def scenario_pause_mid_crc(sample: bytes):
    """精确停在某个 IDAT 块的 CRC 只到 2 字节处：已到行必须可看且像素正确。"""
    import base64
    from unit_check import expected_gray
    # 选第三个 IDAT 块，停在其 CRC 还差 2 字节的位置
    stop = idat_block_ends(sample)[2] - 2
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    # 逐字节级分片，确保能恰好停在 stop
    sent = upload(sid, sample, part=37, pause_at=stop)
    assert sent <= stop, (sent, stop)
    # 把剩余到 stop 的字节补齐（仍不发 end），精确停在 CRC 中途
    if sent < stop:
        status, _ = http("POST", f"{BASE}/api/upload?sid={sid}&end=0",
                         sample[sent:stop])
        assert status == 200
    time.sleep(0.5)
    rows = sse.rows()
    check("精确停在 IDAT 块 CRC 中途时已有像素行", len(rows) > 0)
    check("CRC 未到齐时已到像素与原图逐字节一致", all(
        base64.b64decode(r["data"]["b64"])
        == bytes(expected_gray(x, r["index"]) for x in range(120))
        for r in rows))
    check("CRC 中途停传不产生终态事件",
          sse.events[-1]["_event"] not in ("complete", "error"))
    # 续传剩余全部字节
    status, body = http("POST", f"{BASE}/api/upload?sid={sid}&end=1",
                        sample[stop:])
    check("CRC 中途停传后续传成功",
          status == 200 and json.loads(body).get("committed") is True)
    terminal = sse.wait_terminal()
    check("续传后整图核验通过、260 行齐全",
          terminal["_event"] == "complete" and len(sse.rows()) == 260)
    sse.stop()


def scenario_bad_crc(data: bytes):
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    upload(sid, data, part=80)
    terminal = sse.wait_terminal()
    check("尾块 CRC 失败收到 error/crc_failed",
          terminal["_event"] == "error" and terminal["category"] == "crc_failed")
    # 失败后不允许继续往同一会话上传
    status, body = http("POST", f"{BASE}/api/upload?sid={sid}&end=0", b"")
    check("失败会话再上传被拒（409）", status == 409)
    sse.stop()


def scenario_bad_magic(data: bytes):
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    upload(sid, data, part=40)
    terminal = sse.wait_terminal()
    check("魔数错误收到 error/bad_magic",
          terminal["_event"] == "error" and terminal["category"] == "bad_magic")
    sse.stop()


def scenario_abort_truncation(sample: bytes):
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    upload(sid, sample, part=64, abort_at=len(sample) // 2)
    terminal = sse.wait_terminal()
    check("主动中止按截断处理 error/truncated",
          terminal["_event"] == "error" and terminal["category"] == "truncated")
    sse.stop()


def scenario_illegal_length():
    """声明超长块（长度超过文件实际内容）-> 非法/截断。"""
    import struct, zlib
    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 0, 0, 0, 0)
    def chk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF))
    # 手工把 IDAT 长度改成 999999，实际数据很短
    payload = zlib.compress(b"\x00" * 20)
    png = (b"\x89PNG\r\n\x1a\n" + chk(b"IHDR", ihdr)
           + struct.pack(">I", 999999) + b"IDAT" + payload
           + struct.pack(">I", zlib.crc32(b"IDAT" + payload) & 0xFFFFFFFF)
           + chk(b"IEND", b""))
    sid = new_session()
    sse = SSECollector(sid)
    sse.start()
    upload(sid, png, part=64)
    terminal = sse.wait_terminal()
    check("块长非法/数据不足被判错误",
          terminal["_event"] == "error"
          and terminal["category"] in ("illegal_chunk", "truncated"))
    sse.stop()


def http_range(path: str, value: str, extra_headers: dict | None = None):
    headers = {"Range": value}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(f"{BASE}{path}", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def meta() -> dict:
    status, body = http("GET", f"{BASE}/api/archive/meta")
    assert status == 200, body
    return json.loads(body)


def scenario_next_upload_unaffected(sample: bytes):
    _, archive_before = http("GET", f"{BASE}/api/archive")
    sid = new_session()  # 失败之后立刻开新会话
    sse = SSECollector(sid)
    sse.start()
    upload(sid, sample, part=96)
    terminal = sse.wait_terminal()
    check("失败后仍可上传下一张并成功", terminal["_event"] == "complete")
    _, archive_after = http("GET", f"{BASE}/api/archive")
    check("归档图保持可下载且内容正确", archive_after == sample
          and archive_after == archive_before)
    sse.stop()


def scenario_archive_versions(sample: bytes) -> None:
    """新图可归档、旧链接只对最近两版有效、过期提示、Range 续取原始字节。"""
    for _ in range(2):
        sid = new_session()
        status, _ = http("POST", f"{BASE}/api/upload?sid={sid}&end=1", sample)
        check("版本化前置上传成功", status == 200)

    m = meta()
    current = m["current"]
    check("归档元数据给出当前版本与断点续传链接",
          bool(current) and m.get("resume_url") == f"/api/archive/{current}")
    valid = [v["version"] for v in m["valid_versions"]]
    check("续下载链接对最近两版有效", len(valid) == 2 and current in valid)
    check("meta 给出当前图下载地址", m.get("current_download_url") == "/api/archive?download=1")

    status, full = http("GET", f"{BASE}/api/archive/{current}")
    check("当前版本完整下载", status == 200 and full == sample)
    _, headers, _ = http_range(f"/api/archive/{current}", "bytes=0-0")
    etag = headers.get("ETag")
    cut = len(sample) // 2
    st, hd, first = http_range(f"/api/archive/{current}", f"bytes=0-{cut - 1}")
    check("单段 Range 返回 206 与 Content-Range",
          st == 206 and hd.get("Content-Range") == f"bytes 0-{cut - 1}/{len(sample)}",
          str(hd.get("Content-Range")))
    st2, hd2, second = http_range(f"/api/archive/{current}", f"bytes={cut}-")
    check("续取剩余字节后拼接等于原图",
          st2 == 206 and first + second == full)
    st3, hd3, sfx = http_range(f"/api/archive/{current}", "bytes=-64")
    check("后缀 Range 返回末尾字节", st3 == 206 and sfx == full[-64:])
    st4, hd4, _ = http_range(f"/api/archive/{current}", "bytes=999999999-")
    check("越界 Range 返回 416", st4 == 416
          and hd4.get("Content-Range") == f"bytes */{len(sample)}")
    st5, _, _ = http_range(f"/api/archive/{current}", "bytes=0-9,20-30")
    check("多段 Range 作为单段续传不支持（416）", st5 == 416)
    st6, _, ifr_hit = http_range(f"/api/archive/{current}", "bytes=0-9",
                                 {"If-Range": etag})
    check("If-Range 匹配时返回 206 前段", st6 == 206 and ifr_hit == full[:10])
    st7, _, ifr_miss = http_range(f"/api/archive/{current}", "bytes=0-9",
                                  {"If-Range": '"stale-etag"'})
    check("If-Range 不匹配时退回整图 200", st7 == 200 and ifr_miss == full)

    # 再归档两张：最早的版本被挤出窗口，链接须提示过期
    old_version = valid[-1]
    for _ in range(2):
        sid = new_session()
        http("POST", f"{BASE}/api/upload?sid={sid}&end=1", sample)
    m = meta()
    check("两版窗口外版本进入过期列表", old_version in m["expired"])
    status, body = http("GET", f"{BASE}/api/archive/{old_version}")
    payload = json.loads(body)
    check("过期链接返回 410 且提示过期",
          status == 410 and payload.get("category") == "expired"
          and payload.get("expired") is True)
    status, body = http("GET", f"{BASE}/api/archive/v999999")
    check("从未分配过的版本号返回 404", status == 404)
    status, body = http("GET", f"{BASE}/api/archive/notaversion")
    check("非法版本号返回 404", status == 404)


def scenario_range_semantics() -> None:
    """HEAD 与 /api/archive 当前图同样支持 Range。"""
    req = urllib.request.Request(f"{BASE}/api/archive", method="HEAD")
    with urllib.request.urlopen(req, timeout=15) as resp:
        check("HEAD 当前图返回元数据", resp.status == 200
              and resp.headers.get("Accept-Ranges") == "bytes"
              and int(resp.headers.get("Content-Length", "0")) > 0)
    st, hd, body = http_range("/api/archive?download=1", "bytes=0-7")
    check("/api/archive 仍提供当前图且支持 Range",
          st == 206 and body == b"\x89PNG\r\n\x1a\n")


def main() -> None:
    sample = open(os.path.join(SAMPLES, "drawing.png"), "rb").read()
    bad_crc = open(os.path.join(SAMPLES, "drawing-bad-crc.png"), "rb").read()
    bad_magic = open(os.path.join(SAMPLES, "bad-magic.png"), "rb").read()

    print("== 1. 健康检查与初始归档 ==")
    original_archive = scenario_health_and_archive()
    print("== 2. 完整上传 + 像素逐字节一致 ==")
    scenario_happy_path(sample)
    print("== 3. 归档原子换图 ==")
    scenario_archive_swapped(original_archive, sample)
    print("== 4. CRC 到达前停传 / 续传 ==")
    scenario_pause_resume(sample)
    print("== 4b. 精确停在 IDAT 块 CRC 中途 ==")
    scenario_pause_mid_crc(sample)
    print("== 5. 尾块 CRC 失败 ==")
    scenario_bad_crc(bad_crc)
    print("== 6. 魔数错误 ==")
    scenario_bad_magic(bad_magic)
    print("== 7. 中止（截断） ==")
    scenario_abort_truncation(sample)
    print("== 8. 块长非法 ==")
    scenario_illegal_length()
    print("== 9. 失败后下一张不受影响 ==")
    scenario_next_upload_unaffected(sample)
    print("== 10. 归档版本化 / 单段 Range 续下载 ==")
    scenario_archive_versions(sample)
    print("== 11. 单段 Range 语义 ==")
    scenario_range_semantics()

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
