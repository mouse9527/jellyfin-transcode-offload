"""转码服务接口 v1 的共用部分（只用标准库，Python 3.10+）。

- 读 api/openapi.json，按里面的 schema 校验请求（接口只有这一份定义，服务端和契约测试共用）；
- 能力匹配：目标规格是否在某个后端的能力范围内；
- HTTP 层：Bearer 鉴权、路由、JSON 编解码、错误格式。具体实现（worker / 调度服务）只要提供一个 backend 对象。

backend 需要实现：
    capabilities() -> dict
    submit(request: dict) -> tuple[int, dict]        # 202 新建 / 200 幂等重复；冲突等用 ApiError
    get_job(job_id: str) -> dict | None
    cancel_job(job_id: str) -> dict | None           # 没有这个任务：封住 id 后 raise fenced_error()（404 fenced）

可选（worker 在 device.source=push 时实现；没实现的后端回 404）：
    push_device(report: dict) -> tuple[int, dict]    # POST /v1/device：调度服务推来的设备读数

管理接口（可选，只有配置了管理令牌才开；目前只有调度服务实现）：
    drain_status() -> dict                           # GET    /v1/admin/drain
    set_drain(on: bool, reason: str | None) -> dict  # POST / DELETE /v1/admin/drain
    workers_status() -> dict                         # GET    /v1/admin/workers（读数转发的状态，可选）
    set_push(name: str, on: bool) -> dict            # POST / DELETE /v1/admin/workers/{name}/push（暂停 / 恢复推送，可选）
    list_holds() -> dict                             # GET    /v1/admin/holds（挂起的任务，可选）
    release_hold(job_id: str) -> dict                # DELETE /v1/admin/holds/{job_id}（人工放回队列，可选）
管理令牌和调用方令牌分开：调用方令牌访问 /v1/admin/* 回 403，管理令牌访问其它接口也回 403。
"""

import hmac
import json
import os
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

API_VERSION = "1"
MAX_BODY = 64 * 1024
TERMINAL_STATES = ("succeeded", "failed", "cancelled")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_HERE = os.path.dirname(os.path.abspath(__file__))


def default_openapi_path():
    env = os.environ.get("TOW_OPENAPI")
    if env:
        return env
    for cand in (os.path.join(_HERE, "openapi.json"), os.path.join(_HERE, "..", "api", "openapi.json")):
        if os.path.exists(cand):
            return os.path.normpath(cand)
    raise FileNotFoundError("找不到 openapi.json（设 TOW_OPENAPI，或放在本文件旁边）")


def utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, file=sys.stderr, flush=True)


def wait_for_exit_signal(poll_s=1.0, signals=(signal.SIGTERM, signal.SIGINT), install=None, sleep=None):
    """主线程用：装好 SIGTERM / SIGINT 处理函数，阻塞到收到其中一个，返回信号编号。

    M-770：
    - 不能无超时地等：信号被内核交给子线程时，Python 的处理函数要等主线程执行字节码才跑；
      主线程一直阻塞在锁上就永远跑不到。这里每 poll_s 秒醒一次，处理函数最多晚约 poll_s 秒。
    - 处理函数里不能调 threading.Event.set()：它要取 Event 内部的非重入锁，而主线程在
      Event.wait(timeout) 超时返回、重新拿锁的那一刻也可能正持有这把锁，处理函数在主线程上跑就会等自己，死锁。
      所以处理函数只往列表里追加信号编号（不取 Python 层的锁），主线程用 time.sleep 定时检查。
    install / sleep 只给测试替换用（默认 signal.signal / time.sleep）。
    """
    install = install or signal.signal
    sleep = sleep or time.sleep
    got = []

    def _on_signal(signum, _frame):
        got.append(signum)

    for sig in signals:
        install(sig, _on_signal)
    while not got:
        sleep(poll_s)
    return got[0]


class ApiError(Exception):
    def __init__(self, status, code, message, retryable=False, headers=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.headers = headers or {}

    def body(self):
        return error_body(self.code, self.message, self.retryable)


FENCED_CODE = "fenced"


def fenced_error():
    """DELETE 一个还没有的 id：实现方先把 id 封住（持久化，之后同 id 的提交一律 409），再回 404 fenced。
    调用方只认这个错误码作为「封号确认」；普通的 404 not_found（例如还不会封号的旧版 worker）不算。"""
    return ApiError(404, FENCED_CODE, "没有这个任务；这个 id 已封住，之后同 id 的提交会被拒（409 id_conflict）")


def is_fenced(err):
    """客户端拿到的错误是不是明确的封号确认（404 + code=fenced）。"""
    return isinstance(err, ClientError) and err.status == 404 and err.code == FENCED_CODE


def error_body(code, message, retryable=False):
    return {"error": {"code": code, "message": message, "retryable": bool(retryable)}}


# ---------------------------------------------------------------- schema

class Schema:
    """JSON Schema 子集校验：$ref（文档内）、type（含数组）、enum、required、properties、
    additionalProperties=false、pattern、minLength/maxLength、minimum/maximum、items、maxItems、oneOf、not。"""

    def __init__(self, path=None):
        path = path or default_openapi_path()
        with open(path, encoding="utf-8") as f:
            self.doc = json.load(f)
        self.path = path

    def ref(self, name):
        return {"$ref": "#/components/schemas/" + name}

    def _resolve(self, ref):
        if not ref.startswith("#/"):
            raise ValueError("只支持文档内 $ref：" + ref)
        node = self.doc
        for part in ref[2:].split("/"):
            node = node[part]
        return node

    def errors(self, value, schema, where="$"):
        out = []
        self._check(value, schema, where, out)
        return out

    def validate(self, value, schema_name):
        return self.errors(value, self.ref(schema_name))

    def _check(self, v, s, where, out):
        if "$ref" in s:
            target = self._resolve(s["$ref"])
            # $ref 旁边的 description 等注解忽略
            self._check(v, target, where, out)
            return
        if "oneOf" in s:
            matches = sum(1 for sub in s["oneOf"] if not self.errors(v, sub, where))
            if matches != 1:
                out.append("%s: 需要恰好匹配 oneOf 中的一项（匹配了 %d 项）" % (where, matches))
                return
        if "not" in s and not self.errors(v, s["not"], where):
            out.append("%s: 不能同时满足 %s" % (where, json.dumps(s["not"], ensure_ascii=False)))
        if "type" in s:
            types = s["type"] if isinstance(s["type"], list) else [s["type"]]
            if not any(_is_type(v, t) for t in types):
                out.append("%s: 类型应为 %s" % (where, "/".join(types)))
                return
        if "enum" in s and v not in s["enum"]:
            out.append("%s: 取值应为 %s 之一" % (where, s["enum"]))
        if isinstance(v, str):
            if "minLength" in s and len(v) < s["minLength"]:
                out.append("%s: 长度至少 %d" % (where, s["minLength"]))
            if "maxLength" in s and len(v) > s["maxLength"]:
                out.append("%s: 长度最多 %d" % (where, s["maxLength"]))
            if "pattern" in s and not re.search(s["pattern"], v):
                out.append("%s: 不符合格式 %s" % (where, s["pattern"]))
        if _is_number(v):
            if "minimum" in s and v < s["minimum"]:
                out.append("%s: 不能小于 %s" % (where, s["minimum"]))
            if "maximum" in s and v > s["maximum"]:
                out.append("%s: 不能大于 %s" % (where, s["maximum"]))
        if isinstance(v, dict):
            props = s.get("properties", {})
            for key in s.get("required", []):
                if key not in v:
                    out.append("%s: 缺少字段 %s" % (where, key))
            if s.get("additionalProperties") is False:
                for key in v:
                    if key not in props:
                        out.append("%s: 不允许的字段 %s" % (where, key))
            for key, sub in props.items():
                if key in v:
                    self._check(v[key], sub, "%s.%s" % (where, key), out)
        if isinstance(v, list) and "maxItems" in s and len(v) > s["maxItems"]:
            out.append("%s: 最多 %d 项" % (where, s["maxItems"]))
        if isinstance(v, list) and "items" in s:
            for i, item in enumerate(v):
                self._check(item, s["items"], "%s[%d]" % (where, i), out)


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_type(v, t):
    if t == "object":
        return isinstance(v, dict)
    if t == "array":
        return isinstance(v, list)
    if t == "string":
        return isinstance(v, str)
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return _is_number(v)
    if t == "boolean":
        return isinstance(v, bool)
    if t == "null":
        return v is None
    raise ValueError("未知类型 " + t)


# ---------------------------------------------------------------- 能力匹配

def level_value(level):
    """"5.1" -> 5.1；None -> None。"""
    if level is None:
        return None
    return float(level)


def target_unsupported_reason(target, caps):
    """目标规格在这份能力声明之内就返回 None，否则返回原因（给 422 和日志用）。"""
    if target["container"] not in caps.get("containers", []):
        return "容器 %s 不支持" % target["container"]
    vt = target["video"]
    vcaps = [c for c in caps.get("video", []) if c["codec"] == vt["codec"]]
    if not vcaps:
        return "视频编码 %s 不支持" % vt["codec"]
    reasons = []
    for c in vcaps:
        r = _video_reason(vt, c)
        if r is None:
            break
        reasons.append(r)
    else:
        return "; ".join(reasons)
    at = target["audio"]
    acaps = [c for c in caps.get("audio", []) if c["codec"] == at["codec"]]
    if not acaps:
        return "音频编码 %s 不支持" % at["codec"]
    if not any(at["channels"] <= c["max_channels"] and at["bitrate_kbps"] <= c["max_bitrate_kbps"] for c in acaps):
        return "音频声道或码率超出能力"
    if target["subtitles"]["mode"] not in caps.get("subtitle_modes", []):
        return "字幕模式 %s 不支持" % target["subtitles"]["mode"]
    return None


def _video_reason(vt, c):
    if vt["profile"] not in c["profiles"]:
        return "profile %s 不支持" % vt["profile"]
    if level_value(vt["level"]) > level_value(c["max_level"]) + 1e-9:
        return "level %s 超过 %s" % (vt["level"], c["max_level"])
    if vt["max_width"] > c["max_width"] or vt["max_height"] > c["max_height"]:
        return "分辨率上限 %dx%d 超过 %dx%d" % (vt["max_width"], vt["max_height"], c["max_width"], c["max_height"])
    if vt["dynamic_range"] not in c["dynamic_ranges"]:
        return "动态范围 %s 不支持" % vt["dynamic_range"]
    if vt["rate_control"] not in c["rate_controls"]:
        return "码率模式 %s 不支持" % vt["rate_control"]
    if vt["bitrate_kbps"] > c["max_bitrate_kbps"]:
        return "码率 %dk 超过 %dk" % (vt["bitrate_kbps"], c["max_bitrate_kbps"])
    return None


def estimate_output_bytes(target, duration_s):
    """成品大小估算：目标音视频码率 × 时长，多留 5%（容器开销、VBR 波动）。worker 查本机空间、调度服务派单前查 NAS 空间共用。"""
    kbps = target["video"]["bitrate_kbps"] + target["audio"]["bitrate_kbps"]
    return int(kbps * 1000 / 8 * float(duration_s) * 1.05)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def same_request(a, b):
    return canonical(a) == canonical(b)


def empty_progress():
    return {"percent": None, "speed": None, "out_time_s": None, "eta_s": None}


def new_job(request, now=None, assigned_to=None):
    now = now or utc_now()
    return {
        "id": request["id"],
        "state": "queued",
        "request": request,
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "attempts": 0,
        "assigned_to": assigned_to,
        "progress": empty_progress(),
        "error": None,
        "result": None,
    }


# ---------------------------------------------------------------- 令牌

def read_optional_token(path=None, env=None):
    """和 read_token 一样，但都没有时返回 None（可选的令牌，例如管理令牌）。"""
    try:
        return read_token(path, env)
    except RuntimeError:
        return None
    except FileNotFoundError:
        return None


def read_token(path=None, env=None):
    """先看环境变量，再读文件；去掉首尾空白。都没有就报错（不允许无令牌运行）。"""
    if env and os.environ.get(env):
        return os.environ[env].strip()
    if path:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    raise RuntimeError("没有配置令牌（环境变量 %s 或文件 %s）" % (env, path))


# ---------------------------------------------------------------- HTTP

_JOB_PATH = re.compile(r"^/v1/jobs/([^/]+)$")
ADMIN_PREFIX = "/v1/admin/"
_ADMIN_PUSH = re.compile(r"^/v1/admin/workers/([^/]+)/push$")
_ADMIN_HOLD = re.compile(r"^/v1/admin/holds/([^/]+)$")
WORKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ADMIN_METHODS = ("drain_status", "set_drain")


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, backend, tokens, schema, admin_tokens=None):
        self.tokens = [t.encode() for t in tokens if t]
        if not self.tokens:
            raise ValueError("至少要一个令牌")
        self.admin_tokens = [t.encode() for t in (admin_tokens or []) if t]
        if set(self.admin_tokens) & set(self.tokens):
            # 同一个令牌两种身份 = 调用方也能切 drain，不允许
            raise ValueError("管理令牌不能和调用方令牌相同")
        if self.admin_tokens and not all(callable(getattr(backend, m, None)) for m in ADMIN_METHODS):
            raise ValueError("后端没有实现管理接口（%s）" % ", ".join(ADMIN_METHODS))
        self.backend = backend
        self.schema = schema
        super().__init__(addr, _Handler)


class _Handler(BaseHTTPRequestHandler):
    server_version = "tow/1"
    protocol_version = "HTTP/1.0"  # 每个请求一个连接：出错时不用操心没读完的请求体

    def log_message(self, fmt, *args):  # 只记方法、路径、状态码，不记请求头（令牌）
        pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def _dispatch(self, method):
        status = 500
        try:
            path = urlsplit(self.path).path
            # 先把请求体读完再回应（包括 401），否则关连接时对端可能收到 RST 而读不到响应
            self._raw_body = self._drain_body()
            role = self._role()
            if role is None:
                status = 401
                self._send(401, error_body("unauthorized", "需要有效的 Bearer 令牌"), {"WWW-Authenticate": "Bearer"})
                return
            if path.startswith(ADMIN_PREFIX):
                status, body = self._route_admin(method, path, role)
            elif role != "caller":
                raise ApiError(403, "forbidden", "管理令牌只能用于 %s*" % ADMIN_PREFIX)
            else:
                status, body = self._route(method, path)
            self._send(status, body)
        except ApiError as e:
            status = e.status
            self._send(e.status, e.body(), e.headers)
        except Exception as e:  # noqa: BLE001 —— 任何异常都要回一个合规的错误体
            status = 500
            log("内部错误", method, self.path, repr(e))
            self._send(500, error_body("internal", "内部错误：%s" % type(e).__name__, True))
        finally:
            log(method, urlsplit(self.path).path, status)

    def _role(self):
        """"caller" / "admin" / None。每个令牌都比一遍（常量时间），不因先匹配到就提前返回。"""
        h = self.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            return None
        got = h[len("Bearer "):].strip().encode()
        caller = admin = False
        for t in self.server.tokens:
            caller = hmac.compare_digest(got, t) or caller
        for t in self.server.admin_tokens:
            admin = hmac.compare_digest(got, t) or admin
        if caller:
            return "caller"
        if admin:
            return "admin"
        return None

    def _route_admin(self, method, path, role):
        if not self.server.admin_tokens:
            raise ApiError(404, "not_found", "没有这个接口（管理接口没有启用：没配管理令牌）")
        if role != "admin":
            raise ApiError(403, "forbidden", "需要管理令牌")
        backend = self.server.backend
        if path == ADMIN_PREFIX + "drain":
            if method == "GET":
                return 200, backend.drain_status()
            if method == "POST":
                req = self._read_json() if self._raw_body else {}
                errs = self.server.schema.validate(req, "DrainRequest")
                if errs:
                    raise ApiError(400, "bad_request", "; ".join(errs[:10]))
                return 200, backend.set_drain(True, req.get("reason"))
            if method == "DELETE":
                return 200, backend.set_drain(False, None)
            raise ApiError(405, "bad_request", "只支持 GET / POST / DELETE")
        if path == ADMIN_PREFIX + "workers":
            _need(backend, "workers_status")
            if method != "GET":
                raise ApiError(405, "bad_request", "只支持 GET")
            return 200, backend.workers_status()
        m = _ADMIN_PUSH.match(path)
        if m:
            _need(backend, "set_push")
            name = unquote(m.group(1))
            if not WORKER_NAME_RE.match(name):
                raise ApiError(404, "not_found", "没有这台 worker")
            if method not in ("POST", "DELETE"):
                raise ApiError(405, "bad_request", "只支持 POST / DELETE")
            # POST = 恢复推送，DELETE = 暂停推送（给读数过期演练用，不动 phone-metrics）
            return 200, backend.set_push(name, method == "POST")
        if path == ADMIN_PREFIX + "holds":
            _need(backend, "list_holds")
            if method != "GET":
                raise ApiError(405, "bad_request", "只支持 GET")
            return 200, backend.list_holds()
        m = _ADMIN_HOLD.match(path)
        if m:
            _need(backend, "release_hold")
            job_id = unquote(m.group(1))
            if not JOB_ID_RE.match(job_id):
                raise ApiError(404, "not_found", "没有这个挂起的任务")
            if method != "DELETE":
                raise ApiError(405, "bad_request", "只支持 DELETE")
            return 200, backend.release_hold(job_id)
        raise ApiError(404, "not_found", "没有这个接口")

    def _route(self, method, path):
        backend = self.server.backend
        if path == "/v1/capabilities":
            if method != "GET":
                raise ApiError(405, "bad_request", "只支持 GET")
            return 200, backend.capabilities()
        if path == "/v1/jobs":
            if method != "POST":
                raise ApiError(405, "bad_request", "只支持 POST")
            req = self._read_json()
            errs = self.server.schema.validate(req, "JobRequest")
            if errs:
                raise ApiError(400, "bad_request", "; ".join(errs[:10]))
            return backend.submit(req)
        if path == "/v1/device":
            if not callable(getattr(backend, "push_device", None)):
                raise ApiError(404, "not_found", "没有这个接口")
            if method != "POST":
                raise ApiError(405, "bad_request", "只支持 POST")
            req = self._read_json()
            errs = self.server.schema.validate(req, "DeviceReport")
            if errs:
                raise ApiError(400, "bad_request", "; ".join(errs[:10]))
            return backend.push_device(req)
        m = _JOB_PATH.match(path)
        if m:
            job_id = unquote(m.group(1))
            if not JOB_ID_RE.match(job_id):
                raise ApiError(404, "not_found", "没有这个任务")
            if method == "GET":
                job = backend.get_job(job_id)
            elif method == "DELETE":
                job = backend.cancel_job(job_id)
            else:
                raise ApiError(405, "bad_request", "只支持 GET / DELETE")
            if job is None:
                raise ApiError(404, "not_found", "没有这个任务")
            return 200, job
        raise ApiError(404, "not_found", "没有这个接口")

    def _drain_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad_request", "Content-Length 不对")
        if length > MAX_BODY:
            raise ApiError(413, "bad_request", "请求体太大")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self):
        raw = self._raw_body
        if not raw:
            raise ApiError(400, "bad_request", "缺少请求体")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "bad_request", "请求体不是合法 JSON")

    def _send(self, status, body, headers=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)


def _need(backend, method):
    if not callable(getattr(backend, method, None)):
        raise ApiError(404, "not_found", "没有这个接口")


def start_server(backend, host, port, tokens, schema=None, admin_tokens=None):
    """起服务（后台线程），返回 server；server.server_address 是实际端口（port=0 时随机）。
    admin_tokens 非空才开管理接口（/v1/admin/*）。"""
    srv = ApiServer((host, port), backend, tokens, schema or Schema(), admin_tokens)
    t = threading.Thread(target=srv.serve_forever, name="tow-http", daemon=True)
    t.start()
    return srv


# ---------------------------------------------------------------- 客户端（调度服务调 worker、测试用）

class ClientError(Exception):
    def __init__(self, status, body):
        super().__init__("HTTP %s %s" % (status, body))
        self.status = status
        self.body = body

    @property
    def code(self):
        try:
            return self.body["error"]["code"]
        except (TypeError, KeyError):
            return None

    @property
    def retryable(self):
        try:
            return bool(self.body["error"]["retryable"])
        except (TypeError, KeyError):
            return True


class Client:
    def __init__(self, base_url, token, timeout=15.0):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def call(self, method, path, body=None):
        """返回 (status, json)。网络错误抛 OSError；不按状态码抛异常。"""
        import urllib.error
        import urllib.request
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, {"error": {"code": "internal", "message": raw[:200], "retryable": True}}

    def _ok(self, method, path, body=None, ok=(200,)):
        status, data = self.call(method, path, body)
        if status not in ok:
            raise ClientError(status, data)
        return status, data

    def capabilities(self):
        return self._ok("GET", "/v1/capabilities")[1]

    def submit(self, request):
        return self._ok("POST", "/v1/jobs", request, ok=(200, 202))

    def get(self, job_id):
        return self._ok("GET", "/v1/jobs/" + job_id)[1]

    def cancel(self, job_id):
        return self._ok("DELETE", "/v1/jobs/" + job_id)[1]

    # 管理接口（要管理令牌）
    def drain_status(self):
        return self._ok("GET", ADMIN_PREFIX + "drain")[1]

    def drain(self, reason=None):
        return self._ok("POST", ADMIN_PREFIX + "drain", {"reason": reason} if reason else {})[1]

    def undrain(self):
        return self._ok("DELETE", ADMIN_PREFIX + "drain")[1]

    def workers_status(self):
        return self._ok("GET", ADMIN_PREFIX + "workers")[1]

    def pause_push(self, name):
        return self._ok("DELETE", ADMIN_PREFIX + "workers/%s/push" % name)[1]

    def resume_push(self, name):
        return self._ok("POST", ADMIN_PREFIX + "workers/%s/push" % name)[1]

    def holds(self):
        return self._ok("GET", ADMIN_PREFIX + "holds")[1]

    def release_hold(self, job_id):
        return self._ok("DELETE", ADMIN_PREFIX + "holds/" + job_id)[1]

    # worker 的读数推送（调用方令牌：调度服务调 worker 用的那个）
    def push_device(self, report):
        return self._ok("POST", "/v1/device", report)[1]
