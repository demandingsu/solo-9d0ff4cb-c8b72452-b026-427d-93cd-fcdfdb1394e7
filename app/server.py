"""长幅图纸上传预览服务（仅依赖 Python 标准库）。

接口：
  GET  /                     页面
  POST /api/sessions         新建上传会话            -> {session_id}
  POST /api/upload?sid=..    分片上传（可多次），末片带 end=1；中止带 abort=1
  GET  /api/events?sid=..    SSE：header / row / complete / error / status
  GET  /api/archive?download=1   始终返回上一张已通过整图核验的归档图
  GET  /api/samples/<name>   本地样图
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .png_parser import PNGError, StreamingPNGParser

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")
PROJECT_ROOT = os.path.dirname(APP_DIR)
SAMPLES_DIR = os.path.join(PROJECT_ROOT, "samples")
DATA_DIR = os.environ.get("APP_DATA_DIR", os.path.join(PROJECT_ROOT, "data"))
ARCHIVE_PATH = os.path.join(DATA_DIR, "current.png")
SEED_ARCHIVE = os.path.join(SAMPLES_DIR, "seed.png")
MAX_PART_BYTES = 32 * 1024 * 1024
SESSION_TTL = 30 * 60          # 终态会话保留 30 分钟，便于页面查状态
IDLE_TTL = 15 * 60            # 未终止会话空闲 15 分钟回收

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}

ERROR_MESSAGES = {
    "bad_magic": "PNG 魔数错误：文件头不是合法的 PNG 签名，本次预览已撤下。",
    "illegal_chunk": "数据块非法（未知块类型或块长度非法），本次预览已撤下。",
    "crc_failed": "数据块校验失败：文件内容与 CRC 校验值不符，本次预览已撤下。",
    "truncated": "文件截断：上传在数据完整前停止，本次预览已撤下。",
    "unsupported": "图像格式不受支持：本服务只接受非隔行 8 位灰度 PNG。",
    "decode_error": "图像数据解码失败，本次预览已撤下。",
    "parse_error": "PNG 解析失败，本次预览已撤下。",
}


# --------------------------------------------------------------------------- #
# 上传会话
# --------------------------------------------------------------------------- #
class Session:
    def __init__(self, sid: str):
        self.sid = sid
        self.parser = StreamingPNGParser(on_event=self._on_parser_event)
        self.events: list[dict] = []
        self.listeners: list[threading.Queue] = []
        # RLock：commit 时持锁广播状态事件不会自锁
        self.lock = threading.RLock()
        self.done = False
        self.error_category: str | None = None
        self.error_message: str | None = None
        self.created = time.time()
        self.last_active = time.time()
        self.rows = 0
        self.spool = bytearray()
        self.width: int | None = None
        self.height: int | None = None

    def _on_parser_event(self, event: dict) -> None:
        # 解析器在持锁的 upload 线程内回调，这里不再重复加锁
        if event["type"] == "header":
            self.width = event["width"]
            self.height = event["height"]
        elif event["type"] == "row":
            self.rows += 1
            if self.height and (self.rows == 1 or self.rows % 20 == 0
                                or self.rows == self.height):
                self._emit({
                    "type": "status",
                    "message": f"已接收并还原 {self.rows}/{self.height} 像素行"
                               f"（当前块 CRC 未到也不影响已到行的展示）",
                })
        self._emit(event)

    def _emit(self, event: dict) -> None:
        self.events.append(event)
        for queue in list(self.listeners):
            queue.put(event)

    def broadcast(self, event: dict) -> None:
        with self.lock:
            self._emit(event)

    def add_listener(self) -> "queue.Queue":
        import queue as queue_mod
        q: queue_mod.Queue = queue_mod.Queue()
        with self.lock:
            for event in self.events:
                q.put(event)
            self.listeners.append(q)
        return q

    def remove_listener(self, q: "queue.Queue") -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def fail(self, exc: PNGError) -> None:
        # 持锁调用
        self.done = True
        self.error_category = exc.category
        self.error_message = ERROR_MESSAGES.get(
            exc.category, ERROR_MESSAGES["parse_error"]
        )
        detail = str(exc)
        self._emit({
            "type": "error",
            "category": exc.category,
            "message": self.error_message,
            "detail": detail,
        })
        self.spool.clear()

    def complete(self) -> None:
        # 持锁调用
        self.done = True
        self._emit({
            "type": "complete",
            "width": self.width,
            "height": self.height,
            "rows": self.rows,
        })


class SessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self) -> Session:
        sid = uuid.uuid4().hex
        session = Session(sid)
        with self._lock:
            self._sessions[sid] = session
        return session

    def get(self, sid: str) -> Session | None:
        with self._lock:
            return self._sessions.get(sid)

    def reap(self) -> None:
        now = time.time()
        with self._lock:
            dead = [
                sid for sid, s in self._sessions.items()
                if (s.done and now - s.last_active > SESSION_TTL)
                or (not s.done and now - s.last_active > IDLE_TTL)
            ]
            for sid in dead:
                del self._sessions[sid]


REGISTRY = SessionRegistry()
ARCHIVE_LOCK = threading.Lock()


def ensure_archive_seed() -> None:
    """数据卷首次启动时，用内置样图作为“上一张归档图”。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(ARCHIVE_PATH) and os.path.exists(SEED_ARCHIVE):
        with open(SEED_ARCHIVE, "rb") as src, open(ARCHIVE_PATH + ".tmp", "wb") as dst:
            dst.write(src.read())
        os.replace(ARCHIVE_PATH + ".tmp", ARCHIVE_PATH)


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "LongSheetPNG/1.0"

    def log_message(self, fmt: str, *args) -> None:  # 安静一点
        print("[%s] %s" % (self.log_date_time_string(), fmt % args))

    # -- 工具 ------------------------------------------------------------- #
    def _json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error_json(self, status: int, message: str, category: str = "bad_request") -> None:
        self._json({"ok": False, "category": category, "message": message}, status)

    def _static(self, rel_path: str) -> None:
        # 只允许访问 WEB_DIR 内的普通文件
        target = os.path.normpath(os.path.join(WEB_DIR, rel_path))
        if not target.startswith(WEB_DIR + os.sep) or not os.path.isfile(target):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        ext = os.path.splitext(target)[1]
        body = open(target, "rb").read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # -- 路由 ------------------------------------------------------------- #
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            return self._static("index.html")
        if path in ("/app.js", "/styles.css"):
            return self._static(path.lstrip("/"))
        if path == "/api/health":
            return self._json({"ok": True})
        if path == "/api/archive":
            return self._serve_archive(as_download=query.get("download", ["0"])[0] == "1")
        if path == "/api/events":
            sid = query.get("sid", [""])[0]
            session = REGISTRY.get(sid)
            if session is None:
                return self._error_json(HTTPStatus.NOT_FOUND, "上传会话不存在或已过期")
            return self._serve_sse(session)
        if path.startswith("/api/samples/"):
            return self._serve_sample(path[len("/api/samples/"):])
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path == "/api/sessions":
            session = REGISTRY.create()
            return self._json({"ok": True, "session_id": session.sid})

        if path == "/api/upload":
            sid = query.get("sid", [""])[0]
            session = REGISTRY.get(sid)
            if session is None:
                return self._error_json(HTTPStatus.NOT_FOUND, "上传会话不存在或已过期")
            return self._handle_upload(session, query)

        self.send_error(HTTPStatus.NOT_FOUND)

    # -- 上传分片 --------------------------------------------------------- #
    def _handle_upload(self, session: Session, query: parse_qs) -> None:
        abort = query.get("abort", ["0"])[0] == "1"
        end = query.get("end", ["0"])[0] == "1"
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._error_json(HTTPStatus.LENGTH_REQUIRED, "缺少合法的 Content-Length")
        if length < 0 or length > MAX_PART_BYTES:
            return self._error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"单个分片不能超过 {MAX_PART_BYTES} 字节",
            )
        data = self._read_exact(length)
        if data is None:
            return  # 响应已发送（截断）

        with session.lock:
            session.last_active = time.time()
            if session.done:
                return self._error_json(
                    HTTPStatus.CONFLICT,
                    "该上传会话已结束，请新建会话后再上传下一张",
                    category=session.error_category or "completed",
                )
            if abort:
                session.fail(PNGError(
                    "客户端主动中止，字节流未传完", category="truncated"
                ))
                return self._json({
                    "ok": False, "category": "truncated",
                    "message": ERROR_MESSAGES["truncated"],
                })

            try:
                session.spool.extend(data)
                session.parser.feed(data)
                if end:
                    session.parser.finish()
            except PNGError as exc:
                session.fail(exc)
                return self._json({
                    "ok": False,
                    "category": exc.category,
                    "message": ERROR_MESSAGES.get(exc.category, str(exc)),
                    "detail": str(exc),
                }, HTTPStatus.UNPROCESSABLE_ENTITY)

            if end:
                # 整张核验通过：原子替换归档图，期间下载始终能拿到旧文件
                self._commit_archive(session)
                session.complete()
                session.broadcast({
                    "type": "status",
                    "message": "整图核验通过，正式下载通道已切换为新归档图。",
                })
                return self._json({
                    "ok": True, "committed": True,
                    "width": session.width, "height": session.height,
                    "rows": session.rows,
                })

        return self._json({"ok": True, "committed": False, "rows": session.rows})

    def _read_exact(self, length: int) -> bytes | None:
        chunks: list[bytes] = []
        remaining = length
        try:
            while remaining > 0:
                part = self.rfile.read(min(remaining, 65536))
                if not part:
                    break
                chunks.append(part)
                remaining -= len(part)
        except (ConnectionError, OSError):
            self._error_json(HTTPStatus.BAD_REQUEST,
                             "请求体读取中断，按截断处理", category="truncated")
            return None
        if remaining != 0:
            self._error_json(HTTPStatus.BAD_REQUEST,
                             "请求体声明的字节未传完，按截断处理", category="truncated")
            return None
        return b"".join(chunks)

    @staticmethod
    def _commit_archive(session: Session) -> None:
        with ARCHIVE_LOCK:
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp = ARCHIVE_PATH + "." + session.sid + ".tmp"
            with open(tmp, "wb") as f:
                f.write(session.spool)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, ARCHIVE_PATH)
        session.spool.clear()

    # -- SSE -------------------------------------------------------------- #
    def _serve_sse(self, session: Session) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q = session.add_listener()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = q.get(timeout=15)
                except Exception:
                    # 队列为空时发心跳，防止代理掐连接
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                payload = json.dumps(event, ensure_ascii=False,
                                     default=_sse_default).encode("utf-8")
                self.wfile.write(b"event: " + event["type"].encode() + b"\n")
                self.wfile.write(b"data: " + payload + b"\n\n")
                self.wfile.flush()
                if event["type"] in ("complete", "error"):
                    return
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            session.remove_listener(q)

    # -- 归档与样图 ------------------------------------------------------- #
    def _serve_archive(self, as_download: bool) -> None:
        if not os.path.exists(ARCHIVE_PATH):
            return self._error_json(HTTPStatus.SERVICE_UNAVAILABLE, "暂无归档图")
        body = open(ARCHIVE_PATH, "rb").read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        disposition = "attachment" if as_download else "inline"
        self.send_header("Content-Disposition",
                         f'{disposition}; filename="current.png"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_sample(self, name: str) -> None:
        target = os.path.normpath(os.path.join(SAMPLES_DIR, name))
        if not target.startswith(SAMPLES_DIR + os.sep) or not os.path.isfile(target):
            return self.send_error(HTTPStatus.NOT_FOUND)
        body = open(target, "rb").read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)


def _sse_default(obj):
    if isinstance(obj, (bytes, bytearray)):
        # 行数据转 base64，避免二进制塞进 JSON
        return {"b64": base64.b64encode(bytes(obj)).decode("ascii")}
    raise TypeError(f"无法序列化 {type(obj)!r}")


def main() -> None:
    ensure_archive_seed()
    port = int(os.environ.get("PORT", "8000"))

    def reaper_loop() -> None:
        while True:
            time.sleep(60)
            try:
                REGISTRY.reap()
            except Exception as exc:  # 回收线程不能死
                print("reaper error:", exc)

    threading.Thread(target=reaper_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"长幅图纸服务监听 0.0.0.0:{port}，数据目录 {DATA_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
