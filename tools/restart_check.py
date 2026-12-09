#!/usr/bin/env python3
"""重启一致性自检：换图途中强停服务后，归档状态必须与已提交的 manifest 一致。

该脚本会自行拉起服务（使用独立的临时数据目录与端口），无需预先启动：

    python3 -I tools/restart_check.py
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FAIL = 0


def report(ok: bool, name: str, *detail) -> None:
    global FAIL
    if not ok:
        FAIL += 1
    print(("[PASS] " if ok else "[FAIL] ") + name, *detail)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def chunk(ctype: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def make_png(width: int, height: int, seed: int) -> bytes:
    import random
    rnd = random.Random(seed)
    rows = bytearray()
    for _ in range(height):
        rows.append(0)
        rows.extend(rnd.randbytes(width))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    compressed = zlib.compress(bytes(rows), 1)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", compressed) + chunk(b"IEND", b""))


class Server:
    def __init__(self, data_dir: str, port: int):
        self.data_dir = data_dir
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        env = dict(os.environ, APP_DATA_DIR=self.data_dir, PORT=str(self.port))
        self.proc = subprocess.Popen(
            [sys.executable, "-I", os.path.join(ROOT, "run.py")],
            cwd=ROOT, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                urllib.request.urlopen(self.base + "/api/health", timeout=1).read()
                return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("服务进程提前退出")
                time.sleep(0.05)
        raise RuntimeError("服务未在超时内启动")

    def hard_kill(self) -> None:
        assert self.proc is not None
        os.kill(self.proc.pid, signal.SIGKILL)
        self.proc.wait()
        self.proc = None

    def get(self, path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def meta(self) -> dict:
        return json.loads(self.get("/api/archive/meta")[1])

    def upload(self, png: bytes) -> dict:
        req = urllib.request.Request(self.base + "/api/sessions", data=b"",
                                     method="POST")
        sid = json.loads(urllib.request.urlopen(req, timeout=15).read())["session_id"]
        req = urllib.request.Request(
            f"{self.base}/api/upload?sid={sid}&end=1", data=png, method="POST")
        return json.loads(urllib.request.urlopen(req, timeout=30).read())


def main() -> int:
    data_dir = tempfile.mkdtemp(prefix="longsheet-restart-")
    server = Server(data_dir, free_port())
    a, b, c = (make_png(64, 80, seed) for seed in (11, 22, 33))
    try:
        server.start()
        va = server.upload(a)["version"]
        vb = server.upload(b)["version"]
        committed = server.meta()["current"]
        status, body = server.get("/api/archive")
        assert status == 200 and body == b, "强停前当前图应为 B"

        # 提交已确认后强停。再人为留下“提交前崩溃”的孤儿版本与临时文件。
        server.hard_kill()
        vdir = os.path.join(data_dir, "versions")
        with open(os.path.join(vdir, "v999.png"), "wb") as f:
            f.write(b"orphan-not-in-manifest")
        with open(os.path.join(vdir, ".v999-crashed.tmp"), "wb") as f:
            f.write(b"tmp")
        with open(os.path.join(data_dir, ".manifest.json-crashed.tmp"), "wb") as f:
            f.write(b"tmp")

        server.start()
        status, body = server.get("/api/archive")
        meta = server.meta()
        report(status == 200 and body == b and meta["current"] == committed,
               "重启后当前图与已提交状态一致、不回退", committed)
        report(not os.path.exists(os.path.join(vdir, "v999.png"))
               and not os.path.exists(os.path.join(vdir, ".v999-crashed.tmp"))
               and not os.path.exists(
                   os.path.join(data_dir, ".manifest.json-crashed.tmp")),
               "重启清理提交前孤儿/临时文件")
        report(server.get(f"/api/archive/{vb}")[0] == 200,
               "重启后最近版本续下载链接仍有效", vb)
        status, body = server.get(f"/api/archive/{vb}")
        report(body == b, "续下载链接对应的字节仍是已提交版本")

        # 第三次提交把 A 挤出两版窗口；响应已确认后再强停。
        vc = server.upload(c)["version"]
        status, body = server.get("/api/archive")
        assert status == 200 and body == c
        server.hard_kill()
        server.start()
        status, body = server.get("/api/archive")
        meta = server.meta()
        report(status == 200 and body == c and meta["current"] == vc,
               "已确认的新归档强停后不退回上一版", vc)
        report(server.get(f"/api/archive/{va}")[0] == 410,
               "重启后更早版本仍提示过期", va)
        report(server.get(f"/api/archive/{vb}")[0] == 200,
               "重启后第二版续下载仍有效", vb)
    finally:
        if server.proc is not None:
            server.hard_kill()
        shutil.rmtree(data_dir, ignore_errors=True)
    print(f"\n结果：{'失败' if FAIL else '全部通过'}（{FAIL} 失败）")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
