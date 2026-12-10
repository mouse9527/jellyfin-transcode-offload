"""存储协议：HTTP 源 + 上传（只用标准库，Python 3.10+）。

手机内核不能挂 NAS（M-728），所以手机 worker 不直接读写片库：
- 原片：集群侧按一次性授权（grant）提供 HTTP 源，支持 Range（ffmpeg 直接读 URL、能跳读）；
- 成品：worker 在手机本地写 `.part`、校验通过后 PUT 回来，集群侧校验大小和 SHA-256 后放进原片目录，不覆盖已有文件。

URL（令牌是每次派发生成的随机串，URL 本身就是授权，按秘密处理，日志里只记前 6 位）：
    GET/HEAD  /files/v1/<令牌>/source          原片
    GET/HEAD  /files/v1/<令牌>/sub/<序号>      原片旁的外挂字幕
    HEAD      /files/v1/<令牌>/out/<文件名>    预检：X-Tow-Status = absent / exists / bad_name / unknown_grant
    PUT       /files/v1/<令牌>/out/<文件名>    上传；必须带 Content-Length 和 X-Content-SHA256（十六进制）

文件名只能是 `<basename>.mp4` 或 `<basename>.<后缀>.<srt|ass|ssa|vtt>`。

服务端：FileServer(lookup, on_commit, publish_guard)。lookup(令牌) 返回 grant（dict：source_path、out_dir、basename、subtitles）或 None。

发布（上传的最后一步）有两条保证：
- 不覆盖：只用硬链接（link(2) 在目标已存在时原子地失败）把临时文件放到最终名字；存储不支持硬链接就让上传失败
  （`upload_failed`，不可重试），不退回「先查再 rename」—— 两步之间别人放进同名文件会被覆盖；
- 不和撤销抢：长上传只在开始时查过授权，所以发布时在 publish_guard(令牌) 里再查一次，「查授权 + 放文件 + 登记提交」
  和撤销互斥。授权已收回（任务取消、换机）时只删临时文件，回 410 `upload_failed`（不可重试），不发布、不登记。
  publish_guard 由使用方提供（调度服务用它的库锁和任务状态判断）；不提供时用本服务自己的锁 + lookup 再查一次。
客户端：head_size、probe_out、upload、download、sha256_file。
"""

import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import threading
from contextlib import contextmanager
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

import tow_api

CHUNK = 1 << 20
SIDECAR_EXTS = ("srt", "ass", "ssa", "vtt")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_PATH_RE = re.compile(r"^/files/v1/([^/]+)/(source|sub/\d{1,3}|out/[^/]+)$")


def new_token():
    return os.urandom(24).hex()


def redact(token):
    return (token or "")[:6] + "…"


def allowed_name(name, basename):
    """成品或外挂字幕的文件名是否合法（防止借上传写到别处或覆盖别的文件）。"""
    if not name or "/" in name or "\x00" in name or name.startswith("."):
        return False
    if name == basename + ".mp4":
        return True
    prefix = basename + "."
    if not name.startswith(prefix) or "." not in name[len(prefix):]:
        return False
    middle, _, ext = name[len(prefix):].rpartition(".")
    return ext.lower() in SIDECAR_EXTS and bool(middle) and all(middle.split("."))   # 每一段都非空：不许 a..srt、.chi..srt


def parse_range(header, size):
    """单段 Range -> (start, end)（含 end）；没有 Range 返回 None；不合法抛 ValueError。"""
    if not header:
        return None
    m = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        raise ValueError("bad range")
    if m.group(1) == "":
        n = int(m.group(2))
        if n == 0:
            raise ValueError("empty suffix")
        start, end = max(0, size - n), size - 1
    else:
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
    if start > end or start >= size:
        raise ValueError("unsatisfiable")
    return start, end


# ---------------------------------------------------------------- 服务端

class GrantRevoked(Exception):
    """发布时授权已经收回（任务取消、换机或已结束）。"""


class NoExclusivePublish(OSError):
    """存储不支持硬链接，没法保证不覆盖地发布。"""


class FileServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, lookup, on_commit=None, space_margin=1024 ** 3, publish_guard=None):
        self.lookup = lookup
        self.on_commit = on_commit
        self.space_margin = int(space_margin)
        self.publish_lock = threading.Lock()
        self.publish_guard = publish_guard or self._default_guard
        self._uploads = 0
        self._uploads_lock = threading.Lock()
        super().__init__(addr, _FileHandler)

    def active_uploads(self):
        """正在往存储里写的上传（PUT）个数：写临时文件、校验、发布都算，结束（成功或失败）才减（drain 判空闲用）。"""
        with self._uploads_lock:
            return self._uploads

    @contextmanager
    def _uploading(self):
        with self._uploads_lock:
            self._uploads += 1
        try:
            yield
        finally:
            with self._uploads_lock:
                self._uploads -= 1

    @contextmanager
    def _default_guard(self, token):
        with self.publish_lock:
            if self.lookup(token) is None:
                raise GrantRevoked()
            yield


class _FileHandler(BaseHTTPRequestHandler):
    server_version = "tow-files/1"
    protocol_version = "HTTP/1.1"   # ffmpeg 跳读时复用连接
    timeout = 600                   # 对端卡住（手机休眠、断网）10 分钟就断开，释放线程

    def log_message(self, fmt, *args):
        pass

    # ---------------------------------------------------------- 路由

    def _parse(self):
        m = _PATH_RE.match(urlsplit(self.path).path)
        if not m:
            return None, None, None
        token, what = unquote(m.group(1)), m.group(2)
        if not TOKEN_RE.match(token):
            return token, None, what
        return token, self.server.lookup(token), what

    def do_GET(self):
        self._serve_file(head=False)

    def do_HEAD(self):
        token, grant, what = self._parse()
        if what and what.startswith("out/"):
            self._probe_out(grant, unquote(what[4:]))
            return
        self._serve_file(head=True)

    def do_PUT(self):
        with self.server._uploading():
            self._put()

    def _done(self, method, token, status):
        tow_api.log("files", method, redact(token), status)

    def _status_only(self, status, tow_status, close=False):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("X-Tow-Status", tow_status)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()

    def _json(self, status, body, close=False):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    # ---------------------------------------------------------- 读

    def _serve_file(self, head):
        token, grant, what = self._parse()
        if grant is None or what is None or what.startswith("out/"):
            self._status_only(404, "unknown_grant")
            self._done("HEAD" if head else "GET", token, 404)
            return
        if what == "source":
            path = grant["source_path"]
        else:
            subs = grant.get("subtitles") or []
            i = int(what.split("/")[1])
            if i >= len(subs):
                self._status_only(404, "not_found")
                return
            path = subs[i]
        try:
            f = open(path, "rb")
        except OSError:
            self._status_only(404, "source_missing")
            self._done("GET", token, 404)
            return
        with f:
            size = os.fstat(f.fileno()).st_size
            try:
                rng = parse_range(self.headers.get("Range"), size)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = rng if rng else (0, size - 1)
            length = end - start + 1 if size else 0
            self.send_response(206 if rng else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            if rng:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            if head or length == 0:
                return
            f.seek(start)
            left = length
            try:
                while left > 0:
                    buf = f.read(min(CHUNK, left))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    left -= len(buf)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True   # ffmpeg 跳读时会主动断开，正常

    # ---------------------------------------------------------- 写

    def _probe_out(self, grant, name):
        if grant is None:
            self._status_only(404, "unknown_grant")
        elif not allowed_name(name, grant["basename"]):
            self._status_only(400, "bad_name")
        elif os.path.exists(os.path.join(grant["out_dir"], name)):
            self._status_only(200, "exists")
        else:
            self._status_only(404, "absent")

    def _put(self):
        token, grant, what = self._parse()
        # 出错时不读请求体，直接回应并关连接（客户端先 HEAD 预检，正常情况下走不到这些分支）
        if grant is None or what is None or not what.startswith("out/"):
            self._json(404, tow_api.error_body("not_found", "授权不存在或已收回"), close=True)
            self._done("PUT", token, 404)
            return
        name = unquote(what[4:])
        if not allowed_name(name, grant["basename"]):
            self._json(400, tow_api.error_body("bad_request", "文件名不允许：%s" % name), close=True)
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._json(411, tow_api.error_body("bad_request", "要 Content-Length"), close=True)
            return
        want_sha = (self.headers.get("X-Content-SHA256") or "").strip().lower()
        if not SHA_RE.match(want_sha) or length < 0:
            self._json(400, tow_api.error_body("bad_request", "要 X-Content-SHA256（十六进制）"), close=True)
            return
        out_dir = grant["out_dir"]
        final = os.path.join(out_dir, name)
        if os.path.exists(final):
            self._json(409, tow_api.error_body("output_exists", "已存在：%s" % name), close=True)
            return
        try:
            free = shutil.disk_usage(out_dir).free
        except OSError as e:
            self._json(500, tow_api.error_body("internal", "输出目录不可用：%r" % e, True), close=True)
            return
        if free < length + self.server.space_margin:
            self._json(507, tow_api.error_body("no_space", "剩 %d 字节，要 %d" % (free, length), True), close=True)
            return

        tmp = os.path.join(out_dir, ".%s.%s.upload" % (name, os.urandom(4).hex()))   # 点开头：Jellyfin 不扫
        h = hashlib.sha256()
        got = 0
        try:
            with open(tmp, "xb") as f:
                while got < length:
                    buf = self.rfile.read(min(CHUNK, length - got))
                    if not buf:
                        break
                    f.write(buf)
                    h.update(buf)
                    got += len(buf)
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            _unlink(tmp)
            self.close_connection = True
            tow_api.log("files PUT 写失败", redact(token), repr(e))
            return
        if got != length:
            _unlink(tmp)
            self.close_connection = True
            tow_api.log("files PUT 中断", redact(token), name, got, length)
            return
        sha = h.hexdigest()
        if sha != want_sha:
            _unlink(tmp)
            self._json(422, tow_api.error_body("upload_failed", "SHA-256 不一致", True))
            return
        try:
            with self.server.publish_guard(token):
                placed = _place_no_overwrite(tmp, final)
                if placed and self.server.on_commit:
                    self.server.on_commit(token, name, final, length, sha)
        except GrantRevoked:
            _unlink(tmp)
            tow_api.log("files PUT 发布前授权已收回，丢弃", redact(token), name)
            self._json(410, tow_api.error_body("upload_failed", "上传授权已收回（任务已取消或换机），成品没有发布", False))
            return
        except NoExclusivePublish as e:
            _unlink(tmp)
            self._json(500, tow_api.error_body("upload_failed", "存储端不支持硬链接，不能保证不覆盖，拒绝发布：%r" % e, False))
            return
        except OSError as e:
            _unlink(tmp)
            self._json(500, tow_api.error_body("internal", "放不进去：%r" % e, True))
            return
        if not placed:
            self._json(409, tow_api.error_body("output_exists", "已存在：%s" % name))
            return
        self._json(201, {"path": final, "size_bytes": length, "sha256": sha})
        self._done("PUT", token, 201)


def _unlink(p):
    try:
        os.remove(p)
    except OSError:
        pass


# 用 getattr 取：个别平台的 errno 模块缺其中某些名字，模块加载时不能因此崩
_NO_LINK_ERRNOS = {getattr(errno, n) for n in ("EPERM", "EXDEV", "EMLINK", "ENOTSUP", "EOPNOTSUPP", "ENOSYS") if hasattr(errno, n)}


def _place_no_overwrite(tmp, final, link=None):
    """原子排他地放到 final：只用硬链接，目标已存在时 link 原子地失败（返回 False，不覆盖）。
    存储不支持硬链接时抛 NoExclusivePublish，不退回 rename（rename 会覆盖两步之间别人放进来的同名文件）。
    调用方负责在失败时删临时文件。
    os.link 在调用时才取：Android（Termux）构建的 Python 没有 os.link，不能写成默认参数（模块一加载就 AttributeError）；
    取不到就当作不支持硬链接。"""
    if link is None:
        link = getattr(os, "link", None)
    if link is None:
        raise NoExclusivePublish(errno.ENOSYS, "这个 Python 没有 os.link（例如 Android / Termux 构建），不支持硬链接")
    try:
        link(tmp, final)
    except FileExistsError:
        _unlink(tmp)
        return False
    except OSError as e:
        if e.errno in _NO_LINK_ERRNOS:
            raise NoExclusivePublish(e.errno, "不支持硬链接：%s" % e.strerror)
        raise
    _unlink(tmp)
    return True


def start_file_server(lookup, host, port, on_commit=None, space_margin=1024 ** 3, publish_guard=None):
    srv = FileServer((host, port), lookup, on_commit, space_margin, publish_guard)
    threading.Thread(target=srv.serve_forever, name="tow-files", daemon=True).start()
    return srv


# ---------------------------------------------------------------- 客户端

class TransferError(Exception):
    def __init__(self, code, message, retryable):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def _conn(url, timeout):
    u = urlsplit(url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    target = u.path or "/"
    if u.query:
        target += "?" + u.query
    return cls(u.hostname, u.port, timeout=timeout), target


def join(base, name):
    return base + quote(name, safe="")


def head_size(url, timeout=30):
    """HTTP 源的大小；拿不到抛 TransferError。"""
    conn, target = _conn(url, timeout)
    try:
        conn.request("HEAD", target)
        r = conn.getresponse()
        r.read()
        if r.status == 404:
            raise TransferError("source_missing", "原片不在（%s）" % (r.getheader("X-Tow-Status") or 404), False)
        if r.status != 200 or r.getheader("Content-Length") is None:
            raise TransferError("source_unreachable", "HEAD 原片返回 %d" % r.status, True)
        return int(r.getheader("Content-Length"))
    except OSError as e:
        raise TransferError("source_unreachable", "连不上原片源：%r" % e, True)
    finally:
        conn.close()


def probe_out(url, timeout=30):
    """上传预检：absent / exists / bad_name / unknown_grant；连不上抛 TransferError。"""
    conn, target = _conn(url, timeout)
    try:
        conn.request("HEAD", target)
        r = conn.getresponse()
        r.read()
        return r.getheader("X-Tow-Status") or ("exists" if r.status == 200 else "absent" if r.status == 404 else "error")
    except OSError as e:
        raise TransferError("upload_failed", "连不上上传地址：%r" % e, True)
    finally:
        conn.close()


def sha256_file(path, check=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(CHUNK)
            if not buf:
                break
            h.update(buf)
            if check:
                check()
    return h.hexdigest()


def upload(url, path, sha256=None, timeout=120, check=None, progress=None):
    """PUT 一个文件；成功返回服务端的 {"path", "size_bytes", "sha256"}。
    check()：每块调用一次，可以抛异常中止（取消）；progress(sent, total)。"""
    size = os.path.getsize(path)
    sha256 = sha256 or sha256_file(path, check)
    conn, target = _conn(url, timeout)
    try:
        conn.putrequest("PUT", target)
        conn.putheader("Content-Length", str(size))
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("X-Content-SHA256", sha256)
        conn.endheaders()
        sent = 0
        try:
            with open(path, "rb") as f:
                while True:
                    buf = f.read(CHUNK)
                    if not buf:
                        break
                    conn.send(buf)
                    sent += len(buf)
                    if progress:
                        progress(sent, size)
                    if check:
                        check()
        except (BrokenPipeError, ConnectionResetError):
            pass   # 服务端提前拒绝时会关连接；下面读它的回应
        r = conn.getresponse()
        raw = r.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {}
        if r.status == 201:
            if body.get("sha256") != sha256 or body.get("size_bytes") != size:
                raise TransferError("upload_failed", "服务端回的大小 / 哈希不一致", True)
            return body
        err = (body.get("error") or {}) if isinstance(body, dict) else {}
        code = err.get("code") or "upload_failed"
        if code == "output_exists":
            raise TransferError("output_exists", err.get("message") or "成品已存在", False)
        if r.status == 404:
            raise TransferError("upload_failed", "上传授权已收回（任务可能已在调度服务取消）", False)
        raise TransferError("no_space" if code == "no_space" else "upload_failed",
                            "上传返回 %d：%s" % (r.status, err.get("message") or raw[:200]),
                            bool(err.get("retryable", r.status >= 500)))
    except (OSError, http.client.HTTPException) as e:
        raise TransferError("upload_failed", "上传中断：%r" % e, True)
    finally:
        conn.close()


def download(url, dest, timeout=60, max_bytes=64 * 1024 * 1024):
    """下载小文件（外挂字幕）。"""
    conn, target = _conn(url, timeout)
    try:
        conn.request("GET", target)
        r = conn.getresponse()
        if r.status != 200:
            r.read()
            raise TransferError("source_unreachable", "下载返回 %d" % r.status, r.status >= 500)
        got = 0
        with open(dest, "wb") as f:
            while True:
                buf = r.read(CHUNK)
                if not buf:
                    break
                got += len(buf)
                if got > max_bytes:
                    raise TransferError("source_unreachable", "文件太大", False)
                f.write(buf)
    except OSError as e:
        raise TransferError("source_unreachable", "下载失败：%r" % e, True)
    finally:
        conn.close()


def wait_port(host, port, timeout=5.0):
    """测试用：等端口能连上。"""
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection((host, port), timeout=0.5).close()
            return True
        except OSError:
            time.sleep(0.05)
    return False
