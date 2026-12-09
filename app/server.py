"""长幅图纸上传预览服务（仅依赖 Python 标准库）。

接口：
  GET  /                     页面
  POST /api/sessions         新建上传会话            -> {session_id}
  POST /api/upload?sid=..    分片上传（可多次），末片带 end=1；中止带 abort=1
  GET  /api/events?sid=..    SSE：header / row / complete / error / status
  GET  /api/archive          始终返回“已提交”的当前归档图（支持单段 Range）
  GET  /api/archive/<版本>   某一归档版本的不可变下载地址（支持单段 Range）
  GET  /api/archive/meta     当前版本与最近两版续下载链接（JSON）
  GET  /api/samples/<name>   本地样图

归档一致性：
  * 每个归档版本落盘后 fsync，再用“manifest.json 的原子替换”作为唯一提交点。
    提交确认后即使进程被强停，重启也从 manifest 恢复新版本，不会退回上一版。
  * 续下载链接（带版本号的地址）只对最近两版有效；更早的版本返回 410。
  * 正在传输的旧版本下载可以自然传完（文件在下载结束前不会被删除），
    结束后再回收该版本占用的磁盘空间。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from email.utils import formatdate, parsedate_to_datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from .png_parser import PNGError, StreamingPNGParser

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")
PROJECT_ROOT = os.path.dirname(APP_DIR)
SAMPLES_DIR = os.path.join(PROJECT_ROOT, "samples")
DATA_DIR = os.environ.get("APP_DATA_DIR", os.path.join(PROJECT_ROOT, "data"))
SEED_ARCHIVE = os.path.join(SAMPLES_DIR, "seed.png")
MAX_PART_BYTES = 32 * 1024 * 1024
SESSION_TTL = 30 * 60          # 终态会话保留 30 分钟，便于页面查状态
IDLE_TTL = 15 * 60            # 未终止会话空闲 15 分钟回收
ARCHIVE_RETENTION = 2         # 续下载链接只对最近两版有效
ARCHIVE_HISTORY = 128         # 保留多少条过期版本记录，用于稳定返回 410
STREAM_CHUNK = 64 * 1024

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

VERSION_RE = re.compile(r"^v[0-9]+$")


def _fsync_dir(path: str) -> None:
    """让目录项（rename/unlink）本身也落盘，崩溃后状态才可依赖。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _durable_replace(tmp: str, final: str, sync_dir: str) -> None:
    os.replace(tmp, final)
    _fsync_dir(sync_dir)


def _durable_write_json(path: str, payload: dict, tmp_dir: str) -> None:
    tmp = os.path.join(tmp_dir, f".{os.path.basename(path)}-{uuid.uuid4().hex}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    _durable_replace(tmp, path, os.path.dirname(path))


def _clean_entry(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    vid = raw.get("id")
    if not isinstance(vid, str) or not VERSION_RE.match(vid):
        return None
    try:
        size = int(raw["size"])
        seq = int(raw["seq"])
        committed_at = float(raw.get("committed_at", 0.0))
    except (KeyError, TypeError, ValueError):
        return None
    sha = raw.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64:
        return None
    return {
        "id": vid, "seq": seq, "size": size,
        "sha256": sha.lower(), "committed_at": committed_at,
    }


# --------------------------------------------------------------------------- #
# 归档仓库：版本文件 + manifest 唯一提交点
# --------------------------------------------------------------------------- #
class ArchiveStore:
    def __init__(self, data_dir: str, seed_path: str,
                 retention: int = ARCHIVE_RETENTION,
                 history: int = ARCHIVE_HISTORY) -> None:
        self.data_dir = data_dir
        self.seed_path = seed_path
        self.versions_dir = os.path.join(data_dir, "versions")
        self.manifest_path = os.path.join(data_dir, "manifest.json")
        self.current_path = os.path.join(data_dir, "current.png")
        self.retention = max(1, retention)
        self.history = max(self.retention, history)
        self.lock = threading.RLock()
        self._active_downloads: dict[str, int] = {}
        self.manifest: dict | None = None

        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.versions_dir, exist_ok=True)
        self._cleanup_temps()
        loaded = self._load_manifest()
        if loaded is None:
            self._bootstrap()
        else:
            self.manifest = loaded
            self._reconcile()

    # -- 路径与磁盘 -------------------------------------------------------- #
    def _version_path(self, vid: str) -> str:
        return os.path.join(self.versions_dir, vid + ".png")

    def _cleanup_temps(self) -> None:
        for root in (self.data_dir, self.versions_dir):
            try:
                names = os.listdir(root)
            except OSError:
                continue
            for name in names:
                if name.startswith(".") and name.endswith(".tmp"):
                    try:
                        os.remove(os.path.join(root, name))
                    except OSError:
                        pass

    def _load_manifest(self) -> dict | None:
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        valid = raw.get("valid")
        if not isinstance(valid, list):
            return None
        valid = [e for e in (_clean_entry(x) for x in valid) if e]
        expired_raw = raw.get("expired")
        expired = [e for e in (_clean_entry(x) for x in expired_raw) if e] \
            if isinstance(expired_raw, list) else []
        if not valid:
            return None
        current = raw.get("current")
        if not isinstance(current, str):
            current = valid[0]["id"]
        try:
            next_seq = int(raw.get("next_seq", 1))
        except (TypeError, ValueError):
            next_seq = 1
        return {
            "schema": 1,
            "next_seq": max(next_seq, max(e["seq"] for e in valid) + 1),
            "current": current,
            "valid": valid,
            "expired": expired,
        }

    def _write_manifest(self, manifest: dict) -> None:
        _durable_write_json(self.manifest_path, manifest, self.data_dir)

    def _version_file_ok(self, entry: dict) -> bool:
        path = self._version_path(entry["id"])
        try:
            if os.path.getsize(path) != entry["size"]:
                return False
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(STREAM_CHUNK), b""):
                    digest.update(block)
        except OSError:
            return False
        return digest.hexdigest() == entry["sha256"]

    def _write_version_file(self, vid: str, payload: bytes) -> str:
        final = self._version_path(vid)
        tmp = os.path.join(self.versions_dir, f".{vid}-{uuid.uuid4().hex}.tmp")
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        _durable_replace(tmp, final, self.versions_dir)
        return final

    def _update_current_link(self, vid: str) -> None:
        """兼容旧的 current.png 文件；以硬链接避免复制整张图。"""
        src = self._version_path(vid)
        tmp = os.path.join(self.data_dir, f".current-{uuid.uuid4().hex}.tmp")
        try:
            try:
                os.link(src, tmp)
            except OSError:
                with open(src, "rb") as fs, open(tmp, "wb") as fd:
                    shutil.copyfileobj(fs, fd, STREAM_CHUNK)
                    fd.flush()
                    os.fsync(fd.fileno())
            os.replace(tmp, self.current_path)
            _fsync_dir(self.data_dir)
        except OSError as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            print("更新 current.png 失败（不影响版本下载）:", exc)

    # -- 启动恢复 ---------------------------------------------------------- #
    def _bootstrap(self) -> None:
        """首次启动（或 manifest 损坏）时，把种子/旧 current.png 作为 v1。"""
        source = None
        if os.path.exists(self.current_path):
            source = self.current_path
        elif os.path.exists(self.seed_path):
            source = self.seed_path
        if source is None:
            self.manifest = {
                "schema": 1, "next_seq": 1, "current": None,
                "valid": [], "expired": [],
            }
            self._write_manifest(self.manifest)
            return
        with open(source, "rb") as f:
            payload = f.read()
        vid = "v1"
        self._write_version_file(vid, payload)
        entry = {
            "id": vid, "seq": 1, "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "committed_at": time.time(),
        }
        self.manifest = {
            "schema": 1, "next_seq": 2, "current": vid,
            "valid": [entry], "expired": [],
        }
        self._write_manifest(self.manifest)
        self._update_current_link(vid)

    def _reconcile(self) -> None:
        assert self.manifest is not None
        raw = self.manifest
        seen: set[str] = set()
        valid: list[dict] = []
        for entry in raw["valid"]:
            if entry["id"] in seen or not self._version_file_ok(entry):
                continue
            seen.add(entry["id"])
            valid.append(entry)
            if len(valid) >= self.retention:
                break
        if not valid:
            # 已提交版本文件不可用（磁盘损坏）：退回种子，重新建立可服务状态
            self.manifest = None
            self._bootstrap()
            return
        valid_ids = {e["id"] for e in valid}
        current = raw["current"]
        if current not in valid_ids:
            current = valid[0]["id"]
        expired: list[dict] = []
        for entry in raw["expired"]:
            if entry["id"] in seen or entry["id"] == current:
                continue
            seen.add(entry["id"])
            expired.append(entry)
            if len(expired) >= self.history:
                break
        manifest = {
            "schema": 1,
            "next_seq": max(raw["next_seq"], max(e["seq"] for e in valid) + 1),
            "current": current,
            "valid": valid,
            "expired": expired,
        }
        changed = manifest != raw
        self.manifest = manifest
        if changed:
            self._write_manifest(manifest)
        self._update_current_link(current)
        with self.lock:
            self._gc_locked()
        self._sweep_orphans()

    def _sweep_orphans(self) -> None:
        """删除崩溃在 manifest 提交之前留下的孤儿版本文件。"""
        assert self.manifest is not None
        referenced = {e["id"] for e in self.manifest["valid"]}
        referenced |= {e["id"] for e in self.manifest["expired"]}
        try:
            names = os.listdir(self.versions_dir)
        except OSError:
            return
        for name in names:
            if not name.endswith(".png"):
                continue
            vid = name[:-4]
            if vid not in referenced:
                try:
                    os.remove(os.path.join(self.versions_dir, name))
                except OSError:
                    pass

    # -- 提交 -------------------------------------------------------------- #
    def commit(self, payload: bytes) -> dict:
        """写入新归档版本；manifest 原子的替换成功后才算“已提交”。"""
        data = bytes(payload)
        digest = hashlib.sha256(data).hexdigest()
        # 上传路径已持有会话锁；归档仓库锁仍在此处统一获取
        with self.lock:
            manifest = self.manifest or {
                "schema": 1, "next_seq": 1, "current": None,
                "valid": [], "expired": [],
            }
            seq = int(manifest.get("next_seq", 1))
            used = {e["id"] for e in manifest["valid"]}
            used |= {e["id"] for e in manifest["expired"]}
            while f"v{seq}" in used:
                seq += 1
            vid = f"v{seq}"
            entry = {
                "id": vid, "seq": seq, "size": len(data),
                "sha256": digest, "committed_at": time.time(),
            }
            # 1) 先把版本文件完整落盘
            self._write_version_file(vid, data)
            # 2) 计算新的保留窗口（最近两版有效，更早的标记过期）
            valid = [entry] + list(manifest["valid"])
            expired_new: list[dict] = []
            while len(valid) > self.retention:
                expired_new.append(valid.pop())
            expired = []
            seen_ids = {e["id"] for e in valid}
            for old in expired_new + list(manifest["expired"]):
                if old["id"] in seen_ids:
                    continue
                seen_ids.add(old["id"])
                expired.append(old)
                if len(expired) >= self.history:
                    break
            new_manifest = {
                "schema": 1,
                "next_seq": seq + 1,
                "current": vid,
                "valid": valid,
                "expired": expired,
            }
            # 3) manifest 的原子替换 = 提交点；必须在回复客户端前完成
            self._write_manifest(new_manifest)
            self.manifest = new_manifest
            # 4) 提交点之后才更新兼容文件并回收已过期且无下载的版本
            self._update_current_link(vid)
            self._gc_locked()
            return dict(entry)

    def _gc_locked(self) -> None:
        """回收已过期、且没有正在传输的旧版本文件。"""
        if self.manifest is None:
            return
        valid_ids = {e["id"] for e in self.manifest["valid"]}
        for entry in self.manifest["expired"]:
            vid = entry["id"]
            if vid in valid_ids or self._active_downloads.get(vid, 0) > 0:
                continue
            path = self._version_path(vid)
            if os.path.exists(path):
                try:
                    os.remove(path)
                    _fsync_dir(self.versions_dir)
                except OSError as exc:
                    print(f"回收过期版本 {vid} 失败:", exc)

    # -- 读取 -------------------------------------------------------------- #
    def _find_entry(self, vid: str) -> dict | None:
        assert self.manifest is not None
        for entry in self.manifest["valid"] + self.manifest["expired"]:
            if entry["id"] == vid:
                return entry
        return None

    def _open_locked(self, vid: str):
        entry = self._find_entry(vid)
        if entry is None:
            return ("not_found", None)
        try:
            fd = os.open(self._version_path(vid), os.O_RDONLY)
        except OSError:
            return ("expired", None)
        self._active_downloads[vid] = self._active_downloads.get(vid, 0) + 1
        return ("ok", {
            "id": vid,
            "fd": fd,
            "size": entry["size"],
            "sha256": entry["sha256"],
            "committed_at": entry["committed_at"],
        })

    def open_current(self):
        with self.lock:
            if self.manifest is None or not self.manifest.get("current"):
                return ("not_found", None)
            return self._open_locked(self.manifest["current"])

    def open_version(self, vid: str):
        with self.lock:
            if self.manifest is None:
                return ("not_found", None)
            valid_ids = {e["id"] for e in self.manifest["valid"]}
            if vid in valid_ids:
                return self._open_locked(vid)
            known = self._find_entry(vid) is not None
            if not known and VERSION_RE.match(vid):
                seq = int(vid[1:])
                # 尚未分配过的版本号（含崩溃在提交之前留下的序号）：确实不存在
                if seq >= int(self.manifest.get("next_seq", 1)):
                    return ("not_found", None)
            # 已过期（文件可能已回收）或较早的已分配版本号：统一提示过期
            if known or VERSION_RE.match(vid):
                return ("expired", None)
            return ("not_found", None)

    def release(self, view: dict) -> None:
        vid = view["id"]
        try:
            os.close(view["fd"])
        except OSError:
            pass
        with self.lock:
            count = self._active_downloads.get(vid, 0) - 1
            if count > 0:
                self._active_downloads[vid] = count
            else:
                self._active_downloads.pop(vid, None)
                self._gc_locked()

    def describe_version(self, entry: dict, status: str) -> dict:
        vid = entry["id"]
        expired = status == "expired"
        info = {
            "version": vid,
            "id": vid,
            "status": status,
            "expired": expired,
            "size": entry["size"],
            "sha256": entry["sha256"],
            "etag": f'"{entry["sha256"]}"',
            "committed_at": entry["committed_at"],
            "download_url": None if expired else f"/api/archive/{vid}?download=1",
            "resume_url": None if expired else f"/api/archive/{vid}",
            "url": None if expired else f"/api/archive/{vid}",
            "active_downloads": self._active_downloads.get(vid, 0),
            "file_present": os.path.exists(self._version_path(vid)),
        }
        return info

    def metadata(self) -> dict:
        with self.lock:
            manifest = self.manifest or {
                "current": None, "valid": [], "expired": [],
            }
            current = manifest.get("current")
            valid = [
                self.describe_version(e, "current" if e["id"] == current else "valid")
                for e in manifest.get("valid", [])
            ]
            expired = [
                self.describe_version(e, "expired")
                for e in manifest.get("expired", [])
            ]
            current_info = next(
                (v for v in valid if v["version"] == current), None)
            payload = {
                "ok": True,
                "schema": 1,
                "retention": self.retention,
                "current": current,
                "version": current,
                "download_url": (current_info or {}).get("download_url"),
                "resume_url": (current_info or {}).get("resume_url"),
                "current_url": "/api/archive",
                "current_download_url": "/api/archive?download=1",
                "valid_versions": valid,
                "versions": valid,
                "expired_versions": expired,
                "expired": [e["version"] for e in expired],
            }
            if current_info:
                payload.update({
                    "size": current_info["size"],
                    "sha256": current_info["sha256"],
                    "etag": current_info["etag"],
                    "committed_at": current_info["committed_at"],
                })
            return payload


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
        for queue in self.listeners:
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

    def complete(self, archive: dict | None = None) -> None:
        # 持锁调用
        self.done = True
        event = {
            "type": "complete",
            "width": self.width,
            "height": self.height,
            "rows": self.rows,
        }
        if archive:
            vid = archive["id"]
            event.update({
                "version": vid,
                "archive_version": vid,
                "download_url": f"/api/archive/{vid}?download=1",
                "resume_url": f"/api/archive/{vid}",
            })
        self._emit(event)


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
ARCHIVE_STORE = ArchiveStore(DATA_DIR, SEED_ARCHIVE)


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
def _parse_range_header(value: str, size: int):
    """解析单段 Range。返回 (start, end) / None（无范围）/ 'unsatisfiable'。

    只接受一个区间：这正是断点续传所需的形态；多段请求返回不可满足。
    """
    if not value:
        return None
    text = value.strip()
    if not text.lower().startswith("bytes="):
        return "unsatisfiable"
    spec = text[len("bytes="):].strip()
    if "," in spec:
        return "unsatisfiable"
    if "-" not in spec:
        return "unsatisfiable"
    first, _, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    try:
        if first == "":
            if last == "":
                return "unsatisfiable"
            suffix = int(last)
            if suffix <= 0 or size <= 0:
                return "unsatisfiable"
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(first)
            if start < 0 or start >= size:
                return "unsatisfiable"
            if last == "":
                end = size - 1
            else:
                end = int(last)
                if end < start:
                    return "unsatisfiable"
                end = min(end, size - 1)
    except ValueError:
        return "unsatisfiable"
    return (start, end)


def _if_range_matches(value: str, etag: str, last_modified: str) -> bool:
    value = value.strip()
    if not value:
        return True
    if value.startswith("W/"):
        return False
    if value.startswith('"'):
        return value == etag
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return False
    try:
        ours = parsedate_to_datetime(last_modified)
    except (TypeError, ValueError):
        return False
    return parsed <= ours


class Handler(BaseHTTPRequestHandler):
    server_version = "LongSheetPNG/1.1"
    _head_only = False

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
        if not self._head_only:
            self.wfile.write(body)

    def _error_json(self, status: int, message: str, category: str = "bad_request",
                    extra: dict | None = None) -> None:
        payload = {"ok": False, "category": category, "message": message}
        if extra:
            payload.update(extra)
        self._json(payload, status)

    def _static(self, rel_path: str) -> None:
        # 只允许访问 WEB_DIR 内的普通文件
        target = os.path.normpath(os.path.join(WEB_DIR, rel_path))
        if not target.startswith(WEB_DIR + os.sep) or not os.path.isfile(target):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        ext = os.path.splitext(target)[1]
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not self._head_only:
            self.wfile.write(body)

    # -- 路由 ------------------------------------------------------------- #
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            return self._static("index.html")
        if path in ("/app.js", "/styles.css"):
            return self._static(path.lstrip("/"))
        if path == "/api/health":
            return self._json({"ok": True})
        if path in self._archive_meta_paths() or path in ("/api/archives",):
            return self._json(ARCHIVE_STORE.metadata())
        if path in ("/api/archive", "/api/archive/"):
            if any(query.get(k, ["0"])[0] == "1"
                   for k in ("meta", "info", "links", "versions")):
                return self._json(ARCHIVE_STORE.metadata())
            vid = self._version_query(query)
            as_download = query.get("download", ["0"])[0] == "1"
            if vid:
                return self._serve_archive_version(vid, as_download)
            return self._serve_archive_current(as_download)
        if path.startswith("/api/archive/"):
            return self._route_version_path(
                path[len("/api/archive/"):], query)
        if path == "/api/events":
            sid = query.get("sid", [""])[0]
            session = REGISTRY.get(sid)
            if session is None:
                return self._error_json(HTTPStatus.NOT_FOUND, "上传会话不存在或已过期")
            return self._serve_sse(session)
        if path.startswith("/api/samples/"):
            return self._serve_sample(path[len("/api/samples/"):])
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_HEAD(self) -> None:  # noqa: N802
        self._head_only = True
        try:
            self.do_GET()
        finally:
            self._head_only = False

    @staticmethod
    def _archive_meta_paths() -> tuple[str, ...]:
        return (
            "/api/archive/meta",
            "/api/archive/info",
            "/api/archive/status",
            "/api/archive/links",
            "/api/archive/versions",
            "/api/archive/list",
        )

    @staticmethod
    def _version_query(query: dict) -> str | None:
        for key in ("version", "v", "id", "archive"):
            value = query.get(key)
            if value and value[0].strip():
                return value[0].strip()
        return None

    def _route_version_path(self, rest: str, query: dict):
        rest = unquote(rest).strip("/")
        if rest in ("meta", "info", "status", "links", "versions", "list"):
            return self._json(ARCHIVE_STORE.metadata())
        as_download = query.get("download", ["0"])[0] == "1"
        if rest.startswith("download/"):
            return self._serve_archive_version(rest[len("download/"):], True)
        if rest.startswith("resume/"):
            return self._serve_archive_version(rest[len("resume/"):], as_download)
        if rest.startswith("version/"):
            rest = rest[len("version/"):]
        if rest.endswith(".png"):
            rest = rest[:-4]
        if rest in ("current", "latest"):
            return self._serve_archive_current(as_download)
        if not rest:
            return self._serve_archive_current(as_download)
        return self._serve_archive_version(rest, as_download)

    def do_POST(self) -> None:  # noqa: N802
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
                # 整张核验通过：以 manifest 原子提交为新版本；返回前已落盘。
                # 先核对解析器确认已收尾，避免半成品被提交。
                if not session.parser.finished:
                    session.fail(PNGError("字节流尚未完整结束", category="truncated"))
                    return self._json({
                        "ok": False, "category": "truncated",
                        "message": ERROR_MESSAGES["truncated"],
                    }, HTTPStatus.UNPROCESSABLE_ENTITY)
                try:
                    archive = ARCHIVE_STORE.commit(bytes(session.spool))
                except OSError as exc:
                    # 提交失败不把会话判死：客户端可重试末片
                    return self._error_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        "归档写入失败，请重试末片", category="archive_io_error",
                        extra={"detail": str(exc)})
                session.spool.clear()
                session.complete(archive)
                vid = archive["id"]
                session.broadcast({
                    "type": "status",
                    "message": "整图核验通过，正式下载已切换为当前版本，"
                               f"断点续传链接：/api/archive/{vid}",
                })
                return self._json({
                    "ok": True, "committed": True,
                    "width": session.width, "height": session.height,
                    "rows": session.rows,
                    "version": vid,
                    "archive_version": vid,
                    "download_url": f"/api/archive/{vid}?download=1",
                    "resume_url": f"/api/archive/{vid}",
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

    # -- SSE -------------------------------------------------------------- #
    def _serve_sse(self, session: Session) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        if self._head_only:
            return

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
    def _archive_headers(self, view: dict, status: int, length: int,
                         as_download: bool, filename: str) -> None:
        etag = f'"{view["sha256"]}"'
        last_modified = formatdate(view["committed_at"], usegmt=True)
        self.send_response(status)
        self.send_header("Content-Type", "image/png")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_modified)
        self.send_header("Content-Length", str(length))
        disposition = "attachment" if as_download else "inline"
        self.send_header("Content-Disposition",
                         f'{disposition}; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Archive-Version", view["id"])
        self.send_header("X-Archive-Download",
                         f"/api/archive/{view['id']}?download=1")
        self.send_header("X-Archive-Resume", f"/api/archive/{view['id']}")
        self.send_header("X-Archive-Sha256", view["sha256"])
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range",
                             f"bytes {view['_range'][0]}-{view['_range'][1]}"
                             f"/{view['size']}")
        self.end_headers()

    def _send_range_unsatisfiable(self, size: int) -> None:
        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
        self.send_header("Content-Range", f"bytes */{size}")
        self.send_header("Content-Length", "0")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _serve_view(self, view: dict, as_download: bool, filename: str) -> None:
        size = view["size"]
        etag = f'"{view["sha256"]}"'
        last_modified = formatdate(view["committed_at"], usegmt=True)

        range_value = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if range_value and if_range and not _if_range_matches(
                if_range, etag, last_modified):
            range_value = None
        rng = _parse_range_header(range_value or "", size)
        if rng == "unsatisfiable":
            return self._send_range_unsatisfiable(size)

        if rng is None:
            start, end = 0, size - 1
            status = HTTPStatus.OK
        else:
            start, end = rng
            status = HTTPStatus.PARTIAL_CONTENT
        length = max(0, end - start + 1) if size else 0

        view["_range"] = (start, end)
        try:
            self._archive_headers(view, status, length, as_download, filename)
        finally:
            view.pop("_range", None)
        if self._head_only or length == 0:
            return

        try:
            os.lseek(view["fd"], start, os.SEEK_SET)
            remaining = length
            while remaining > 0:
                block = os.read(view["fd"], min(STREAM_CHUNK, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _serve_archive_current(self, as_download: bool) -> None:
        status, view = ARCHIVE_STORE.open_current()
        if status != "ok":
            return self._error_json(HTTPStatus.SERVICE_UNAVAILABLE, "暂无归档图",
                                    category="no_archive")
        try:
            self._serve_view(view, as_download, "current.png")
        finally:
            ARCHIVE_STORE.release(view)

    def _serve_archive_version(self, vid: str, as_download: bool) -> None:
        vid = (vid or "").strip()
        status, view = ARCHIVE_STORE.open_version(vid)
        if status == "expired":
            meta = ARCHIVE_STORE.metadata()
            return self._error_json(
                HTTPStatus.GONE,
                "该归档版本的续下载链接已过期：只有最近两版仍可续传，"
                "请从当前版本重新开始下载。",
                category="expired",
                extra={
                    "expired": True,
                    "version": vid,
                    "current": meta.get("current"),
                    "current_download_url": meta.get("current_download_url"),
                    "download_url": meta.get("download_url"),
                })
        if status != "ok":
            return self._error_json(
                HTTPStatus.NOT_FOUND, "归档版本不存在", category="not_found",
                extra={"version": vid})
        try:
            self._serve_view(view, as_download, f"archive-{vid}.png")
        finally:
            ARCHIVE_STORE.release(view)

    def _serve_sample(self, name: str) -> None:
        target = os.path.normpath(os.path.join(SAMPLES_DIR, name))
        if not target.startswith(SAMPLES_DIR + os.sep) or not os.path.isfile(target):
            return self.send_error(HTTPStatus.NOT_FOUND)
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not self._head_only:
            self.wfile.write(body)


def _sse_default(obj):
    if isinstance(obj, (bytes, bytearray)):
        # 行数据转 base64，避免二进制塞进 JSON
        return {"b64": base64.b64encode(bytes(obj)).decode("ascii")}
    raise TypeError(f"无法序列化 {type(obj)!r}")


def main() -> None:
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
