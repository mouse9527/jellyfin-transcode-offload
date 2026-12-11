"""k8s 调度服务：接口 v1 的聚合实现（只用 Python 标准库）。

对调用方（Jellyfin 插件）它就是一个转码服务：收任务、排队；对内把任务派给手机 worker（同一个接口）。
- 每台手机并发 1：只把任务派给「健康、accepting、本服务没有派过活」的 worker；
- 健康检查：每 health_s 秒 GET /v1/capabilities；最后一次成功的能力声明存库，手机离线时也知道它能做什么；
- 重试：worker 报可重试的失败就换另一台重试；ffmpeg / 校验失败计次数（max_attempts），过热、让位、失联、重启不计；
- 单台离线降级：只剩一台时，被排除过的那台也可以接；两台都离线就排队等；
- 存储方式按 worker 配置（storage）：
  - path：调用方路径 <-> worker 路径，按最长前缀映射（ConfigMap 里的 path_map，可按 worker 覆盖）；
  - http：worker 不能挂 NAS（小米 14，M-728）。每次派发生成一次性授权，本服务自己的文件端口（files）提供原片 HTTP 源（Range），
    接收成品上传并写进原片目录（tow_files 存储协议）；调用方路径 -> 本服务挂载路径用 local_path_map（空 = 同一路径）。
    派发结束（成功、失败、取消、换机）就收回授权；成功时核对存储端确实收到了成品；
- worker 的设备状态（温度、电量、充电、温控档位）和 ffmpeg 版本在 capabilities.workers[] 里转出；
- 状态持久化在本地 SQLite（集群里是 local PV，不放 NAS）；
- drain（暂停接单）：管理接口 POST / DELETE /v1/admin/drain 运行中切换，不用重启；打开后新提交回 503 draining（可重试），
  不再派单，已派出的照常跑完；状态存库，重启后保持；GET /v1/admin/drain 报是否已空闲（给片库整理脚本用，见 SCHEDULER.md）；
- 读数转发：worker 配了 metrics_url（phone-metrics 的 /api/v1/phones/<名字>）的，每 metrics.poll_s 秒取一次，
  新鲜的读数推给 worker（POST /v1/device）。推送失败只记日志。状态和暂停 / 恢复推送在管理接口 /v1/admin/workers 下；
- 电源 / 读数中止（battery_low、device_stale）不算失败次数，但单独计次：同优先级里中止过的往后排，
  同一任务中止到 max_power_aborts 次就挂起（不再自动派发，对外仍是 queued + hold 字段），管理接口 DELETE /v1/admin/holds/{id} 放回；
- 派单前查成品目录的剩余空间（space.min_free_bytes + 预估成品大小），不够就留在队里。

用法：python tow_scheduler.py --config /etc/tow/scheduler.json
"""

import argparse
import contextlib
import copy
import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time

import tow_api
import tow_files

DEFAULT_CONFIG = {
    "instance": "tow-scheduler",
    "listen": "0.0.0.0",
    "port": 8080,
    "token_env": "TOW_CALLER_TOKEN",
    "token_file": None,
    # 管理令牌（drain 开关）：和调用方令牌分开，Jellyfin 插件拿不到；没配就不开管理接口
    "admin_token_env": "TOW_ADMIN_TOKEN",
    "admin_token_file": None,
    "drain_retry_after_s": 600,
    # 待取消的旧任务：取消请求发出后改用 GET 核对，隔这么久还没停就再发一次取消
    "orphan_recancel_s": 120.0,
    "db": "/state/scheduler.sqlite3",
    "workers": [],
    "path_map": [],
    "max_attempts": 3,
    # 同一任务因过热（thermal）被 worker 停止的次数上限：到了就失败、不再自动重排（0 = 不限）。
    # worker 过热会停掉任务、从头再转（M-736：不能 SIGSTOP 暂停），不设上限的话一部总是转不完的长片会反复占住队首
    "max_thermal_stops": 3,
    # 同一任务因电量不足（battery_low）或读数过期（device_stale）被中止的次数到这个数就挂起（hold），要人工放回（0 = 不挂起）
    "max_power_aborts": 2,
    # 读数转发：worker 配 metrics_url 才转发；poll_s 取数间隔（phone-metrics 30 秒采一次）
    "metrics": {"poll_s": 15.0, "timeout_s": 5.0},
    # 派单前查成品目录的剩余空间：剩余 < min_free_bytes + 预估成品大小就不派、留在队里。0 = 不查。
    # 成品目录按 local_path_map 映射成本服务的挂载路径（本服务要能看到片库）
    # 预估成品大小 = 目标音视频码率 × 原片时长（请求的 source.duration_s）× 1.05；不知道时长就按 unknown_duration_s（4 小时）估，偏保守
    "space": {"min_free_bytes": 0, "unknown_duration_s": 14400.0, "log_every_s": 600.0},
    "tick_s": 5.0,
    "health_s": 60.0,
    "lost_after_s": 900.0,
    "retry_backoff_s": 60.0,
    "dispatch_windows": [],
    "paused": False,
    "retain_days": 30,
    "http_timeout_s": 15.0,
    # http 方式 worker 用：本服务的文件端口（原片 HTTP 源 + 成品上传）。base_url 是手机访问这个端口的地址
    "files": {"enabled": False, "listen": "0.0.0.0", "port": 8081, "base_url": None, "space_margin_bytes": 2 * 1024 ** 3},
    "local_path_map": [],
}

SIDECAR_EXTS = (".srt", ".ass", ".ssa", ".vtt")

# 这些失败是环境原因，不算这部片的重试次数
UNCOUNTED = {"thermal", "preempted", "worker_lost", "worker_restarted", "busy", "unhealthy", "output_busy", "no_space",
             "battery_low", "device_stale"}
# 电源 / 读数中止：不算失败次数，但单独计次（power_aborts），到 max_power_aborts 就挂起
POWER_CODES = ("battery_low", "device_stale")
ACTIVE = ("running", "verifying")


def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return merge(DEFAULT_CONFIG, json.load(f))


# ---------------------------------------------------------------- 纯函数

def map_path(path, mapping, direction):
    """按最长前缀映射。direction='to_worker'：caller -> worker；'to_caller'：反过来。映射不了返回 None。"""
    src_key, dst_key = ("caller", "worker") if direction == "to_worker" else ("worker", "caller")
    best = None
    for m in mapping:
        prefix = m[src_key].rstrip("/")
        if path == prefix or path.startswith(prefix + "/"):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, m[dst_key].rstrip("/"))
    if best is None:
        return None
    rest = path[len(best[0]):]
    out = best[1] + rest
    # 防止 ".." 跳出映射目录
    if posixpath.normpath(out) != out.rstrip("/") and posixpath.normpath(out) != out:
        return None
    return out


def map_local(path, mapping, to_local=True):
    """调用方路径 <-> 本服务挂载路径；mapping 为空表示同一路径。"""
    if not mapping:
        return path
    pm = [{"caller": m["caller"], "worker": m["local"]} for m in mapping]
    return map_path(path, pm, "to_worker" if to_local else "to_caller")


def list_sidecars(source_path, listdir=os.listdir):
    """原片旁的外挂字幕：<原片名>.<后缀>.<srt|ass|ssa|vtt>。"""
    d, name = posixpath.split(source_path)
    stem = posixpath.splitext(name)[0]
    try:
        names = sorted(listdir(d))
    except OSError:
        return []
    return [posixpath.join(d, n) for n in names
            if n.startswith(stem + ".") and n.lower().endswith(SIDECAR_EXTS) and n != name]


def in_windows(windows, now_struct):
    """windows：["00:00-08:00", "22:30-23:59"]（本地时间）；空表示全天。支持跨零点。"""
    if not windows:
        return True
    minute = now_struct.tm_hour * 60 + now_struct.tm_min
    for w in windows:
        a, b = w.split("-")
        start = int(a[:2]) * 60 + int(a[3:5])
        end = int(b[:2]) * 60 + int(b[3:5])
        if start <= end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:
            return True
    return False


def worker_job_id(job_id, n):
    wid = "%s.d%d" % (job_id, n)
    if len(wid) <= 128:
        return wid
    return "%s.d%d" % (hashlib.sha1(job_id.encode()).hexdigest()[:40], n)


def failure_decision(error, attempts, max_attempts):
    """worker 报失败后怎么办。返回 ("fail" | "retry", 新的计数次数)。"""
    if not error.get("retryable"):
        return "fail", attempts
    counted = attempts + (0 if error.get("code") in UNCOUNTED else 1)
    if counted >= max_attempts:
        return "fail", counted
    return "retry", counted


_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d{1,9})?(Z|[+-]00:?00)$")


def metrics_to_report(snap, extra_age_s=0.0):
    """phone-metrics 的单台快照（/api/v1/phones/<名字>）-> 推给 worker 的读数（DeviceReport）。
    不新鲜（fresh=false）、没有采集时间或没有电池读数的返回 (None, 原因)：不推，worker 到截止点自然进入 device_stale。"""
    if not isinstance(snap, dict):
        return None, "快照不是 JSON 对象"
    if not snap.get("fresh"):
        return None, "phone-metrics 说读数不新鲜（fresh=false，age_seconds=%s）" % snap.get("age_seconds")
    m = _ISO_RE.match(str(snap.get("collected_at") or ""))
    if not m:
        return None, "collected_at 格式不对：%r" % snap.get("collected_at")
    bat = snap.get("battery")
    if not isinstance(bat, dict):
        return None, "没有电池读数"
    thermal = snap.get("thermal") if isinstance(snap.get("thermal"), dict) else {}
    age = snap.get("age_seconds")
    if not isinstance(age, (int, float)) or isinstance(age, bool) or age < 0:
        return None, "age_seconds 不对：%r" % (age,)

    def num(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def integer(v, lo=None, hi=None):
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return None
        v = int(round(v))
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            return None
        return v

    plugged = bat.get("plugged")
    if isinstance(plugged, list):
        plugged = [p for p in ("ac", "usb", "wireless", "dock") if p in plugged]
    else:
        plugged = None
    charging = bat.get("charging")
    return {
        "collected_at": m.group(1) + (m.group(2) or "") + "Z",
        "age_s": round(float(age) + max(0.0, float(extra_age_s)), 3),
        "battery_temp_c": num(bat.get("temperature_celsius")),
        "battery_level": integer(bat.get("level_percent"), 0, 100),
        "charging": charging if isinstance(charging, bool) else None,
        "plugged": plugged,
        "cpu_temp_c": num(thermal.get("cpu_max_celsius")),
        "thermal_status": integer(thermal.get("status_code"), 0),
    }, None


def estimate_output(req, space_cfg):
    """派单前的成品大小预估（字节）：目标音视频码率 × 原片时长 × 1.05；请求里没有时长就按 space.unknown_duration_s 算。"""
    duration = req["source"].get("duration_s")
    if not duration:
        duration = float(space_cfg.get("unknown_duration_s") or 14400.0)
    return tow_api.estimate_output_bytes(req["target"], duration)


def without_hints(req):
    """去掉只是提示、不决定「是不是同一个任务」的字段：source.duration_s（只用来估空间）。"""
    req = copy.deepcopy(req)
    req.get("source", {}).pop("duration_s", None)
    return req


def same_job(stored, request):
    """同一个 id 重交是不是同一份请求：比较时不看 source.duration_s。旧版插件交过、没收到应答，升级后带上片长重交，
    或者反过来，都算同一份（回 200 取回已有任务，不回 409）。jobs.request 本身不存片长（另存 job_hints，见 _submit_locked）。"""
    return tow_api.same_request(without_hints(stored), without_hints(request))


def fetch_json(url, timeout):
    """GET 一个 JSON（phone-metrics 不要令牌）。网络错误抛 OSError，内容不是 JSON 抛 ValueError。"""
    import urllib.request
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def pick_worker(target, idle, caps_of, excluded):
    """从空闲 worker 里挑一台能做这个目标的；优先没失败过的，只剩被排除的也可以（单台降级）。"""
    capable = [w for w in idle if caps_of.get(w) and tow_api.target_unsupported_reason(target, caps_of[w]) is None]
    if not capable:
        return None
    fresh = [w for w in capable if w not in excluded]
    return (fresh or capable)[0]


# ---------------------------------------------------------------- 存储

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    request TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    dispatches INTEGER NOT NULL DEFAULT 0,
    assigned_to TEXT,
    worker_job_id TEXT,
    progress TEXT,
    error TEXT,
    result TEXT,
    excluded TEXT NOT NULL DEFAULT '[]',
    not_before REAL NOT NULL DEFAULT 0,
    last_seen REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS workers (
    name TEXT PRIMARY KEY,
    caps TEXT,
    last_seen REAL
);
CREATE TABLE IF NOT EXISTS grants (
    token TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    worker_job_id TEXT NOT NULL,
    dispatch_n INTEGER NOT NULL DEFAULT 0,
    sent INTEGER NOT NULL DEFAULT 0,
    source_path TEXT NOT NULL,
    out_dir TEXT NOT NULL,
    basename TEXT NOT NULL,
    subtitles TEXT NOT NULL DEFAULT '[]',
    committed TEXT NOT NULL DEFAULT '[]',
    created REAL NOT NULL,
    revoked REAL
);
CREATE INDEX IF NOT EXISTS grants_wjob ON grants(worker_job_id);
CREATE TABLE IF NOT EXISTS orphans (
    worker TEXT NOT NULL,
    worker_job_id TEXT NOT NULL,
    PRIMARY KEY (worker, worker_job_id)
);
CREATE TABLE IF NOT EXISTS pending_dispatches (
    worker_job_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    worker TEXT NOT NULL,
    dispatch_n INTEGER NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fenced (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS thermal_stops (
    job_id TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    last REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS power_aborts (
    job_id TEXT PRIMARY KEY,
    n INTEGER NOT NULL,
    last REAL NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS holds (
    job_id TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    since TEXT NOT NULL,
    stops INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS job_hints (
    job_id TEXT PRIMARY KEY,
    duration_s REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)

    def q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def x(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).rowcount

    @contextlib.contextmanager
    def transaction(self):
        """几条写入要么都生效、要么都不生效。整段持有库锁（别的线程的读写等它结束），出异常就回滚。不支持嵌套。
        COMMIT 也在异常处理里：提交失败（例如 SQLITE_BUSY）时 SQLite 会把事务留着，必须在放锁之前回滚，
        否则这条共享连接一直停在没提交的事务里——之后别的写入（例如 drain 开关）会混进这笔事务，重启后跟着丢。"""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                self._rollback_quietly()
                raise

    def _rollback_quietly(self):
        if not self.db.in_transaction:
            return
        try:
            self.db.execute("ROLLBACK")
        except sqlite3.Error as e:   # 回滚本身也失败：记下来，抛出原来的错误
            tow_api.log("回滚失败：%r" % e)


def _j(v):
    return None if v is None else json.dumps(v, ensure_ascii=False)


def _l(s):
    return None if s is None else json.loads(s)


def row_to_job(r):
    return {
        "id": r["id"],
        "state": r["state"],
        "request": json.loads(r["request"]),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
        "attempts": int(r["dispatches"]),
        "assigned_to": r["assigned_to"],
        "progress": _l(r["progress"]) or tow_api.empty_progress(),
        "error": _l(r["error"]),
        "result": _l(r["result"]),
    }


# ---------------------------------------------------------------- 调度服务

class WorkerState:
    def __init__(self, spec, client):
        self.name = spec["name"]
        self.spec = spec
        self.client = client
        self.enabled = bool(spec.get("enabled", True))
        self.healthy = False
        self.accepting = False
        self.reasons = ["not_checked"]
        self.last_seen = None
        self.next_health = 0.0
        self.device = None
        self.ffmpeg_version = None
        self.storage = spec.get("storage", "path")
        # 读数转发（C1）：phone-metrics -> 本服务 -> worker 的 POST /v1/device
        self.metrics_url = spec.get("metrics_url")
        self.push_enabled = True        # 管理接口可暂停（只在内存里，重启后恢复）
        self.relay = {"last_fetch_at": None, "fetch_error": None, "fresh": None, "collected_at": None, "age_s": None,
                      "readings": None, "last_push_at": None, "push_result": None, "push_error": None}


def _worker_token(spec):
    if spec.get("token"):
        return spec["token"]
    return tow_api.read_token(spec.get("token_file"), spec.get("token_env"))


class Scheduler:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = Store(cfg["db"])
        self.workers = {}
        for spec in cfg["workers"]:
            client = tow_api.Client(spec["url"], _worker_token(spec), timeout=float(cfg["http_timeout_s"]))
            self.workers[spec["name"]] = WorkerState(spec, client)
        self.caps = {r["name"]: json.loads(r["caps"]) for r in self.store.q("SELECT name, caps FROM workers") if r["caps"]}
        self.stop_event = threading.Event()
        self.kick = threading.Event()
        self.files_srv = None
        # 本进程里正在派的 worker 任务 id（已经决定派、worker 的提交还没返回）；和 drain 开关一样只在库锁里读写。
        # 同时记在库里的 pending_dispatches：进程在派发途中退出（Pod 重启）时留下的记录，启动后逐条向 worker 核对
        self.inflight = set()
        self._cancel_sent = {}
        self._unfenced_logged = set()   # 回过普通 404、没确认封号的 (worker, worker 任务 id)，只记一次日志
        self._space_logged = {}         # 任务 id -> 上次记「空间不够、暂不派」日志的时间
        self._relay_logged = {}         # (worker, fetch|push) -> 上次记的失败原因
        self.disk_usage = shutil.disk_usage
        rows = self.store.q("SELECT value FROM settings WHERE key='drain'")
        self.drain = json.loads(rows[0]["value"]) if rows else None
        if self.drain:
            tow_api.log("drain 仍然打开（%s 起，原因：%s）：不接新任务、不派单" % (self.drain["since"], self.drain.get("reason")))

    # ---------------------------------------------------------- 路径

    def path_map(self, worker):
        spec = self.workers[worker].spec
        return spec.get("path_map") or self.cfg["path_map"]

    def worker_path(self, path, worker):
        """调用方路径在某台 worker 上怎么访问：path 方式映射成 worker 路径，http 方式映射成本服务的挂载路径。"""
        if self.workers[worker].storage == "http":
            return map_local(path, self.cfg["local_path_map"])
        return map_path(path, self.path_map(worker), "to_worker")

    def mappable(self, path):
        return any(self.worker_path(path, w) is not None for w in self.workers)

    # ---------------------------------------------------------- 文件端口（http 方式）

    # 授权有效 = 没收回，且它那次派发仍是这个任务当前的派发：已派出（running / verifying 且 worker_job_id 一致），
    # 或正在派（queued、派发编号就是这次、还没派完 —— 手机收到请求可能比本服务记下 running 更早开始读原片）。
    # 取消、失联换机、失败重排都会改任务状态或 worker_job_id（重排后 sent=1 的授权不再算「正在派」），授权随即失效，不等下一轮收回
    # 调用方一发取消（cancel_requested 置位，在等手机的取消 RPC 之前）授权就失效：RPC 返回前任务还是 running，不能靠状态判断
    _LIVE_GRANT = ("SELECT g.* FROM grants g JOIN jobs j ON j.id = g.job_id "
                   "WHERE g.token=? AND g.revoked IS NULL AND j.cancel_requested = 0 AND ("
                   "(j.state IN ('running','verifying') AND j.worker_job_id = g.worker_job_id) "
                   "OR (j.state = 'queued' AND j.dispatches = g.dispatch_n AND g.sent = 0))")

    def grant_lookup(self, token):
        rows = self.store.q(self._LIVE_GRANT, (token,))
        if not rows:
            return None
        r = rows[0]
        return {"source_path": r["source_path"], "out_dir": r["out_dir"], "basename": r["basename"],
                "subtitles": json.loads(r["subtitles"])}

    @contextlib.contextmanager
    def grant_publish_guard(self, token):
        """发布和撤销互斥：在库锁里再查一次授权，放文件和登记提交也在锁里做完。
        任务状态（取消、换机、重排）都在同一把锁里改，所以要么发布在先（成品算这次派发的），要么撤销在先（只清暂存）。"""
        with self.store.lock:
            if not self.store.q(self._LIVE_GRANT, (token,)):
                raise tow_files.GrantRevoked()
            yield

    def grant_commit(self, token, name, path, size, sha):
        with self.store.lock:
            rows = self.store.q("SELECT committed FROM grants WHERE token=?", (token,))
            if not rows:
                return
            committed = json.loads(rows[0]["committed"]) + [{"name": name, "path": path, "size_bytes": size, "sha256": sha}]
            self.store.x("UPDATE grants SET committed=? WHERE token=?", (json.dumps(committed, ensure_ascii=False), token))
        tow_api.log("存储端收到 %s（%d 字节）" % (path, size))

    def revoke_grants(self, now):
        """派发已经结束的授权收回；收回超过一天的删掉。"""
        active = {r["worker_job_id"] for r in self.store.q(
            "SELECT worker_job_id FROM jobs WHERE state IN ('running','verifying') AND worker_job_id IS NOT NULL")}
        active |= {r["worker_job_id"] for r in self.store.q("SELECT worker_job_id FROM pending_dispatches")}   # 还没核对完的派发
        for r in self.store.q("SELECT token, worker_job_id FROM grants WHERE revoked IS NULL"):
            if r["worker_job_id"] not in active:
                self.store.x("UPDATE grants SET revoked=? WHERE token=?", (now, r["token"]))
        self.store.x("DELETE FROM grants WHERE revoked IS NOT NULL AND revoked < ?", (now - 86400,))

    # ---------------------------------------------------------- 接口

    def capabilities(self):
        workers = []
        known = []
        busy = {r["assigned_to"] for r in self.store.q("SELECT assigned_to FROM jobs WHERE state IN ('running','verifying')")}
        for w in self.workers.values():
            if w.name in self.caps:
                known.append(self.caps[w.name])
            workers.append({
                "name": w.name,
                "healthy": w.enabled and w.healthy,
                "accepting": w.enabled and w.healthy and w.accepting and w.name not in busy,
                "health_reasons": (["disabled"] if not w.enabled else []) + list(w.reasons),
                "last_seen_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(w.last_seen)) if w.last_seen else None,
                "job_id": next((r["id"] for r in self.store.q(
                    "SELECT id FROM jobs WHERE state IN ('running','verifying') AND assigned_to=?", (w.name,))), None),
                "ffmpeg_version": w.ffmpeg_version,
                "device": w.device,
            })
        counts = {r["state"]: r["n"] for r in self.store.q("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")}
        reasons = []
        draining = self.drain is not None
        if draining:
            reasons.append("draining")
        if self.cfg.get("paused"):
            reasons.append("paused")
        if not in_windows(self.cfg["dispatch_windows"], time.localtime()):
            reasons.append("outside_window")
        healthy = any(w["healthy"] for w in workers)
        if not healthy:
            reasons.append("no_healthy_worker")
        return {
            "api_version": tow_api.API_VERSION,
            "implementation": "tow-scheduler",
            "instance": self.cfg["instance"],
            "healthy": healthy,
            "accepting": bool(self.workers) and not draining,   # 调度服务总是排队接收；没有 worker 或 drain 时不接
            "health_reasons": reasons,
            "max_concurrency": sum(1 for w in self.workers.values() if w.enabled),
            "running": counts.get("running", 0) + counts.get("verifying", 0),
            "queued": counts.get("queued", 0),
            "containers": sorted({c for k in known for c in k.get("containers", [])}),
            "video": _dedupe([v for k in known for v in k.get("video", [])]),
            "audio": _dedupe([a for k in known for a in k.get("audio", [])]),
            "subtitle_modes": sorted({m for k in known for m in k.get("subtitle_modes", [])}),
            "storage": {"source": ["path"], "output": ["path"]},
            "workers": workers,
        }

    def submit(self, request):
        # 查重、查 drain、入库在同一把库锁里：drain 打开（set_drain 返回）之后不会再有新任务入库
        with self.store.lock:
            return self._submit_locked(request)

    def _submit_locked(self, request):
        rows = self.store.q("SELECT * FROM jobs WHERE id=?", (request["id"],))
        if rows:
            # 同一份请求重交只是取回已有任务，drain 时也照常回 200
            if same_job(json.loads(rows[0]["request"]), request):
                if request["source"].get("duration_s"):
                    # 第一次交的没带片长（旧版插件），这次带了：补记下来，估空间更准
                    self.store.x("INSERT OR IGNORE INTO job_hints (job_id, duration_s) VALUES (?,?)",
                                 (request["id"], float(request["source"]["duration_s"])))
                return 200, self._job_out(rows[0])
            raise tow_api.ApiError(409, "id_conflict", "id 已被另一份请求占用")
        if self.store.q("SELECT 1 FROM fenced WHERE id=?", (request["id"],)):
            raise tow_api.ApiError(409, "id_conflict", "这个 id 已经被取消过，不能再提交")
        if self.drain is not None:
            raise tow_api.ApiError(503, "draining", "调度服务暂停接单（drain），稍后用同一个 id 重交", True,
                                   {"Retry-After": str(int(self.cfg["drain_retry_after_s"]))})
        if not self.workers:
            raise tow_api.ApiError(503, "unhealthy", "没有配置 worker", True)
        if "path" not in request["source"] or request["output"].get("upload"):
            raise tow_api.ApiError(422, "unsupported_target", "调度服务只接受 source.path / output.directory（存储方式由它和 worker 之间决定）")
        for p in [request["source"]["path"]] + ([request["output"]["directory"]] if request["output"].get("directory") else []):
            if not self.mappable(p):
                raise tow_api.ApiError(400, "path_not_mapped", "路径不在映射表内：%s" % p)
        known = [self.caps[w] for w in self.workers if w in self.caps and self.workers[w].enabled]
        if known and all(tow_api.target_unsupported_reason(request["target"], c) for c in known):
            raise tow_api.ApiError(422, "unsupported_target", tow_api.target_unsupported_reason(request["target"], known[0]))
        now = tow_api.utc_now()
        # jobs.request 里不存提示字段（片长另存 job_hints）：带库回退到不认识 duration_s 的旧版时，
        # 插件去掉片长用同一个 id 重交，旧版拿库里这份逐字比较也是同一份请求（回 200 找回原任务，不回 409）
        try:
            with self.store.transaction():
                self.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, progress) VALUES (?,?,?,?,?,?)",
                             (request["id"], json.dumps(without_hints(request), ensure_ascii=False), "queued", now, now,
                              _j(tow_api.empty_progress())))
                if request["source"].get("duration_s"):
                    self.store.x("INSERT OR REPLACE INTO job_hints (job_id, duration_s) VALUES (?,?)",
                                 (request["id"], float(request["source"]["duration_s"])))
        except sqlite3.IntegrityError:
            return self._submit_locked(request)
        self.kick.set()
        return 202, self.get_job(request["id"])

    def get_job(self, job_id):
        rows = self.store.q("SELECT * FROM jobs WHERE id=?", (job_id,))
        return self._job_out(rows[0]) if rows else None

    def _job_out(self, r):
        """接口里的任务：挂起的任务 state 仍是 queued（v1 的枚举不变），另带 hold 字段。"""
        job = row_to_job(r)
        self._apply_hints(r["id"], job["request"])          # 原样回显请求：片长另存，这里补回去
        if r["state"] == "queued":
            h = self.store.q("SELECT reason, since, stops FROM holds WHERE job_id=?", (r["id"],))
            if h:
                job["hold"] = {"reason": h[0]["reason"], "since": h[0]["since"], "stops": int(h[0]["stops"])}
        return job

    def _apply_hints(self, job_id, req):
        h = self.store.q("SELECT duration_s FROM job_hints WHERE job_id=?", (job_id,))
        if h and h[0]["duration_s"]:
            req["source"]["duration_s"] = h[0]["duration_s"]
        return req

    def cancel_job(self, job_id):
        with self.store.lock:
            rows = self.store.q("SELECT * FROM jobs WHERE id=?", (job_id,))
            if not rows:
                # 和 worker 一样：取消一个还没有的 id 就封住它，之后同 id 的提交 409（接口 v1 的约定）
                self.store.x("INSERT OR IGNORE INTO fenced (id, created) VALUES (?,?)", (job_id, time.time()))
                raise tow_api.fenced_error()
        r = rows[0]
        if r["state"] in tow_api.TERMINAL_STATES:
            return row_to_job(r)
        self.store.x("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
        self.store.x("DELETE FROM holds WHERE job_id=?", (job_id,))
        if r["state"] in ACTIVE and r["assigned_to"] in self.workers:
            try:
                remote = self.workers[r["assigned_to"]].client.cancel(r["worker_job_id"])
                if (remote or {}).get("state") not in tow_api.TERMINAL_STATES:
                    # worker 收到了取消但还没停下来（它最多等 30 秒就返回）：记成待取消，确认停下之前不算空闲
                    self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (r["assigned_to"], r["worker_job_id"]))
            except (tow_api.ClientError, OSError, ValueError) as e:
                # 只有明确的封号确认（404 fenced）才算 worker 上没有；普通 404（旧版 worker 不封号）照样记成待取消
                if not tow_api.is_fenced(e):
                    self._note_unfenced(r["assigned_to"], r["worker_job_id"], e)
                    self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (r["assigned_to"], r["worker_job_id"]))
        now = tow_api.utc_now()
        self.store.x("UPDATE jobs SET state='cancelled', updated_at=?, finished_at=?, error=? "
                     "WHERE id=? AND state NOT IN ('succeeded','failed','cancelled')",
                     (now, now, _j({"code": "cancelled", "message": "调用方取消", "retryable": False}), job_id))
        self.kick.set()
        return self.get_job(job_id)

    # ---------------------------------------------------------- drain（管理接口）

    def set_drain(self, on, reason=None):
        """打开 / 关闭 drain，先写库再改内存，都在库锁里（和提交、派发互斥）。重复打开不改起始时间和原因。"""
        with self.store.lock:
            if on and self.drain is None:
                state = {"since": tow_api.utc_now(), "reason": reason}
                self.store.x("INSERT OR REPLACE INTO settings (key, value) VALUES ('drain', ?)", (json.dumps(state, ensure_ascii=False),))
                self.drain = state
                tow_api.log("drain 打开：不接新任务、不派单（原因：%s）" % reason)
            elif not on and self.drain is not None:
                self.store.x("DELETE FROM settings WHERE key='drain'")
                self.drain = None
                tow_api.log("drain 关闭：恢复接单和派单")
            status = self.drain_status()
        self.kick.set()
        return status

    def drain_status(self):
        """idle = 以下都为 0：
        - running：已派出没结束的任务（running / verifying）；
        - dispatching：发出了、结果还没确认的派发（本进程正在派的，加上重启前留下、还没向 worker 核对的）；
        - uploads_in_progress：文件端口正在写存储的上传；
        - orphans：worker 上待取消的旧任务（失联换机、取消还没停下、派发结果不明），要 worker 确认已到终态或没有这个任务才移除。"""
        with self.store.lock:
            active = self.store.q("SELECT id, state, assigned_to FROM jobs WHERE state IN ('running','verifying') ORDER BY id")
            queued = self.store.q("SELECT COUNT(*) AS n FROM jobs WHERE state='queued'")[0]["n"]
            held = self.store.q("SELECT COUNT(*) AS n FROM holds h JOIN jobs j ON j.id = h.job_id WHERE j.state='queued'")[0]["n"]
            orphans = self.store.q("SELECT worker, worker_job_id FROM orphans ORDER BY worker, worker_job_id")
            pending = {r["worker_job_id"] for r in self.store.q("SELECT worker_job_id FROM pending_dispatches")}
            dispatching = len(pending | self.inflight)
            drain = self.drain
        uploads = self.files_srv.active_uploads() if self.files_srv is not None else 0
        idle = not active and dispatching == 0 and uploads == 0 and not orphans
        return {
            "draining": drain is not None,
            "since": drain["since"] if drain else None,
            "reason": drain.get("reason") if drain else None,
            "idle": idle,
            "drained": drain is not None and idle,
            "running": len(active),
            "dispatching": dispatching,
            "uploads_in_progress": uploads,
            "queued": int(queued),
            "held": int(held),            # 挂起的任务含在 queued 里，和 queued 一样不影响 idle
            "orphans": len(orphans),
            "active_jobs": [{"id": r["id"], "state": r["state"], "assigned_to": r["assigned_to"]} for r in active],
        }

    # ---------------------------------------------------------- 读数转发（C1）

    def relay_metrics(self, now=None, only=None):
        """每台配了 metrics_url 的 worker：从 phone-metrics 取一次读数，新鲜的推给 worker（POST /v1/device）。
        取数或推送失败只记日志和状态（GET /v1/admin/workers），不影响派单；worker 收不到新读数会自己在截止点进入 device_stale。"""
        timeout = float((self.cfg.get("metrics") or {}).get("timeout_s") or 5.0)
        for w in self.workers.values():
            if not w.metrics_url or (only and w.name != only):
                continue
            t0 = time.monotonic()
            try:
                snap = fetch_json(w.metrics_url, timeout)
                report, why = metrics_to_report(snap, time.monotonic() - t0)
            except (OSError, ValueError) as e:
                snap, report, why = None, None, "取不到 phone-metrics：%s" % type(e).__name__
            with self.store.lock:
                w.relay["last_fetch_at"] = tow_api.utc_now()
                w.relay["fetch_error"] = why
                if isinstance(snap, dict):
                    w.relay["fresh"] = bool(snap.get("fresh"))
                    w.relay["collected_at"] = snap.get("collected_at")
                    age = snap.get("age_seconds")
                    w.relay["age_s"] = age if isinstance(age, (int, float)) and not isinstance(age, bool) else None
                if report is not None:
                    w.relay["readings"] = report
                enabled = w.push_enabled
            if why:
                self._relay_log(w, "fetch", why)
            if report is None or not enabled:
                continue
            report = dict(report, age_s=round(report["age_s"] + (time.monotonic() - t0), 3))
            try:
                ack = w.client.push_device(report)
                err = None
            except tow_api.ClientError as e:
                ack, err = None, "worker 回 %s %s" % (e.status, e.code)
            except (OSError, ValueError) as e:
                ack, err = None, "推不到 worker：%s" % type(e).__name__
            with self.store.lock:
                w.relay["last_push_at"] = tow_api.utc_now()
                w.relay["push_result"] = ack
                w.relay["push_error"] = err
                if ack and ack.get("accepted") and not w.accepting:
                    w.next_health = 0.0     # 冷启动后的第一份读数：下一轮就重新看能不能接任务，不等 health_s
            if err:
                self._relay_log(w, "push", err)

    def _relay_log(self, w, kind, msg):
        """同一台 worker 同一种失败只在原因变化时记一次，免得每 15 秒刷屏。"""
        key = (w.name, kind)
        if self._relay_logged.get(key) != msg:
            self._relay_logged[key] = msg
            tow_api.log("读数转发 %s（%s）：%s" % (w.name, kind, msg))

    def _relay_view(self, w):
        with self.store.lock:
            return dict(w.relay, name=w.name, metrics_url=w.metrics_url, push_enabled=w.push_enabled)

    def workers_status(self):
        return {"workers": [self._relay_view(w) for _, w in sorted(self.workers.items())]}

    def set_push(self, name, on):
        """暂停 / 恢复给这台 worker 推读数（读数过期演练用）。没有这台 worker 回 404。"""
        w = self.workers.get(name)
        if w is None:
            raise tow_api.ApiError(404, "not_found", "没有这台 worker：%s" % name)
        with self.store.lock:
            changed = w.push_enabled != bool(on)
            w.push_enabled = bool(on)
        if changed:
            tow_api.log("读数转发 %s：%s" % (name, "恢复推送" if on else "暂停推送（管理员）"))
        return self._relay_view(w)

    def run_metrics(self):
        poll = float((self.cfg.get("metrics") or {}).get("poll_s") or 15.0)
        while not self.stop_event.is_set():
            try:
                self.relay_metrics()
            except Exception as e:  # noqa: BLE001 —— 转发出错不能让线程退出
                tow_api.log("读数转发出错：%r" % e)
            self.stop_event.wait(poll)

    # ---------------------------------------------------------- 挂起（管理接口）

    def list_holds(self):
        rows = self.store.q("SELECT h.job_id, h.reason, h.since, h.stops, j.request FROM holds h JOIN jobs j ON j.id = h.job_id "
                            "WHERE j.state='queued' ORDER BY h.since, h.job_id")
        return {"holds": [{"id": r["job_id"], "reason": r["reason"], "since": r["since"], "stops": int(r["stops"]),
                           "basename": (json.loads(r["request"]).get("output") or {}).get("basename")} for r in rows]}

    def release_hold(self, job_id):
        """人工放回队列：去掉挂起、清零电源 / 读数中止次数，任务回到正常排序。没有这个挂起的任务回 404。"""
        with self.store.transaction():
            rows = self.store.q("SELECT j.state FROM holds h JOIN jobs j ON j.id = h.job_id WHERE h.job_id=?", (job_id,))
            if not rows or rows[0]["state"] != "queued":
                raise tow_api.ApiError(404, "not_found", "没有这个挂起的任务")
            self.store.x("DELETE FROM holds WHERE job_id=?", (job_id,))
            self.store.x("DELETE FROM power_aborts WHERE job_id=?", (job_id,))
            self.store.x("UPDATE jobs SET not_before=0 WHERE id=? AND state='queued'", (job_id,))
        tow_api.log("任务 %s 由管理员放回队列（去掉挂起）" % job_id)
        self.kick.set()
        return self.get_job(job_id)

    # ---------------------------------------------------------- 调度循环

    def run_forever(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 —— 一次循环出错不能让调度停掉
                tow_api.log("调度循环出错：%r" % e)
            self.kick.wait(float(self.cfg["tick_s"]))
            self.kick.clear()

    def tick(self, now=None):
        now = now or time.time()
        self.refresh_health(now)
        self.reconcile_pending(now)
        self.track(now)
        self.revoke_grants(now)
        self.cancel_orphans()
        self.dispatch(now)
        self.prune(now)

    def refresh_health(self, now, force=False):
        for w in self.workers.values():
            if not w.enabled or (not force and now < w.next_health):
                continue
            w.next_health = now + float(self.cfg["health_s"])
            try:
                caps = w.client.capabilities()
            except (tow_api.ClientError, OSError, ValueError) as e:
                w.healthy = w.accepting = False
                w.reasons = ["unreachable:%s" % type(e).__name__]
                continue
            w.healthy = bool(caps.get("healthy"))
            w.accepting = bool(caps.get("accepting"))
            w.reasons = list(caps.get("health_reasons") or [])
            w.last_seen = time.time()
            w.device = caps.get("device")
            w.ffmpeg_version = caps.get("ffmpeg_version")
            need = "http" if w.storage == "http" else "path"
            have = (caps.get("storage") or {"source": ["path"]}).get("source", [])
            if need not in have:
                w.healthy = w.accepting = False
                w.reasons.append("storage_mismatch:%s" % need)
            stored = {k: caps[k] for k in ("containers", "video", "audio", "subtitle_modes") if k in caps}
            if self.caps.get(w.name) != stored:
                self.caps[w.name] = stored
                self.store.x("INSERT OR REPLACE INTO workers (name, caps, last_seen) VALUES (?,?,?)",
                             (w.name, json.dumps(stored), w.last_seen))

    def track(self, now):
        for r in self.store.q("SELECT * FROM jobs WHERE state IN ('running','verifying')"):
            w = self.workers.get(r["assigned_to"])
            if w is None:
                self._failed_remote(r, {"code": "worker_lost", "message": "worker %s 已不在配置里" % r["assigned_to"], "retryable": True}, now)
                continue
            try:
                remote = w.client.get(r["worker_job_id"])
            except tow_api.ClientError as e:
                if e.status == 404:
                    self._failed_remote(r, {"code": "worker_lost", "message": "worker %s 上没有这个任务了" % w.name, "retryable": True}, now)
                continue
            except (OSError, ValueError):
                if r["last_seen"] and now - r["last_seen"] > float(self.cfg["lost_after_s"]):
                    self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (w.name, r["worker_job_id"]))
                    self._failed_remote(r, {"code": "worker_lost", "message": "worker %s 失联超过 %ds" % (w.name, self.cfg["lost_after_s"]), "retryable": True}, now)
                continue
            self._apply_remote(r, w, remote, now)

    def _guarded_update(self, r, sets, args):
        """只在任务还是我们读到的那个状态、那次派发时才写，避免和取消抢着写。"""
        return self.store.x("UPDATE jobs SET %s WHERE id=? AND worker_job_id=? AND state IN ('running','verifying')" % sets,
                            tuple(args) + (r["id"], r["worker_job_id"]))

    def _apply_remote(self, r, w, remote, now):
        st = remote.get("state")
        ts = tow_api.utc_now()
        progress = _j(remote.get("progress") or tow_api.empty_progress())
        if st in ("queued", "running", "verifying"):
            self._guarded_update(r, "state=?, progress=?, last_seen=?, updated_at=?",
                                 ("verifying" if st == "verifying" else "running", progress, now, ts))
        elif st == "succeeded":
            if w.storage == "http":
                problem = self._check_committed(r, remote.get("result"))
                if problem:
                    self._failed_remote(r, {"code": "upload_failed", "message": problem, "retryable": True}, now)
                    return
            result = self._map_result(remote.get("result"), w.name)
            if result is None:
                self._guarded_update(r, "state='failed', finished_at=?, updated_at=?, error=?, progress=?",
                                     (ts, ts, _j({"code": "path_not_mapped", "message": "成品路径映射不回调用方：%s" % (remote.get("result") or {}).get("path"), "retryable": False}), progress))
                return
            self._guarded_update(r, "state='succeeded', finished_at=?, updated_at=?, result=?, error=NULL, progress=?, last_seen=?",
                                 (ts, ts, _j(result), progress, now))
            tow_api.log("任务 %s 在 %s 上完成" % (r["id"], w.name))
        elif st == "failed":
            self._failed_remote(r, remote.get("error") or {"code": "internal", "message": "worker 没给原因", "retryable": True}, now)
        elif st == "cancelled":
            if r["cancel_requested"]:
                return
            self._failed_remote(r, {"code": "worker_lost", "message": "worker %s 上任务被取消" % w.name, "retryable": True}, now)

    def _thermal_stops(self, job_id):
        rows = self.store.q("SELECT n FROM thermal_stops WHERE job_id=?", (job_id,))
        return int(rows[0]["n"]) if rows else 0

    def _power_aborts(self, job_id):
        rows = self.store.q("SELECT n FROM power_aborts WHERE job_id=?", (job_id,))
        return int(rows[0]["n"]) if rows else 0

    def _failed_remote(self, r, error, now):
        decision, attempts = failure_decision(error, int(r["attempts"]), int(self.cfg["max_attempts"]))
        ts = tow_api.utc_now()
        if error.get("code") in POWER_CODES and error.get("retryable"):
            self._power_abort(r, error, decision, attempts, ts, now)
            return
        thermal = error.get("code") == "thermal" and error.get("retryable")
        if not thermal:
            self._apply_failure(r, error, decision, attempts, ts, now, None)
            return
        # 过热不计 max_attempts（环境原因），但单独计次：同一任务过热停止到上限就不再自动重排，免得一直占住队首。
        # 读计数、改任务状态、写计数在同一个事务里：要么都生效，要么都不生效（任务还是 running、下一轮照样能看到这次过热），
        # 不会出现「任务已经重排、计数没写上」而漏记一次
        with self.store.transaction():
            thermal_n = self._thermal_stops(r["id"]) + 1
            limit = int(self.cfg.get("max_thermal_stops") or 0)
            if limit and thermal_n >= limit:
                err = dict(error, retryable=False,
                           message="%s（同一任务已因过热停止 %d 次，不再自动重排；手机散热改善后可重新提交）" % (error.get("message", ""), thermal_n))
                done = self._apply_failure(r, err, "fail_final", attempts, ts, now, thermal_n)
            else:
                done = self._apply_failure(r, error, decision, attempts, ts, now, thermal_n)
            if done:
                self._record_thermal(r["id"], thermal_n, now)

    def _apply_failure(self, r, error, decision, attempts, ts, now, thermal_n):
        """按 decision 把任务记成失败或重新排队，返回是否真的改了（任务还是读到的那次派发）。"""
        if decision == "fail_final":
            done = self._guarded_update(r, "state='failed', attempts=?, finished_at=?, updated_at=?, error=?", (attempts, ts, ts, _j(error)))
            tow_api.log("任务 %s 失败：%s" % (r["id"], error.get("message")))
            return done
        if decision == "fail":
            err = dict(error)
            if error.get("retryable"):
                err["message"] = "%s（已重试 %d 次）" % (error.get("message", ""), attempts)
                err["retryable"] = False
            done = self._guarded_update(r, "state='failed', attempts=?, finished_at=?, updated_at=?, error=?", (attempts, ts, ts, _j(err)))
            tow_api.log("任务 %s 失败：%s" % (r["id"], err.get("message")))
            return done
        excluded = json.loads(r["excluded"] or "[]")
        if r["assigned_to"] and r["assigned_to"] not in excluded:
            excluded.append(r["assigned_to"])
        done = self._guarded_update(r, "state='queued', attempts=?, assigned_to=NULL, worker_job_id=NULL, updated_at=?, error=?, "
                                       "excluded=?, not_before=?, last_seen=NULL",
                                    (attempts, ts, _j(error), json.dumps(excluded), now + float(self.cfg["retry_backoff_s"])))
        tow_api.log("任务 %s 在 %s 上失败（%s%s），重新排队" % (r["id"], r["assigned_to"], error.get("code"),
                                                         "，第 %d 次过热" % thermal_n if thermal_n else ""))
        return done

    def _power_abort(self, r, error, decision, attempts, ts, now):
        """电量不足 / 读数过期：不算失败次数（UNCOUNTED），但单独计次；到 max_power_aborts 次就挂起（不再自动派发，等人工放回）。
        重排、计次、挂起在同一个事务里：要么都生效，要么都不生效（任务还是 running，下一轮照样能看到这次中止）。"""
        with self.store.transaction():
            n = self._power_aborts(r["id"]) + 1
            done = self._apply_failure(r, error, decision, attempts, ts, now, None)
            if not done:
                return
            self.store.x("INSERT OR REPLACE INTO power_aborts (job_id, n, last, reason) VALUES (?,?,?,?)",
                         (r["id"], n, now, error.get("code")))
            limit = int(self.cfg.get("max_power_aborts") or 0)
            if decision == "retry" and limit and n >= limit:
                self.store.x("INSERT OR REPLACE INTO holds (job_id, reason, since, stops) VALUES (?,?,?,?)",
                             (r["id"], error.get("code"), ts, n))
                tow_api.log("任务 %s 因 %s 已中止 %d 次，挂起：不再自动派发，等人工放回（DELETE /v1/admin/holds/%s）"
                            % (r["id"], error.get("code"), n, r["id"]))

    def _record_thermal(self, job_id, n, now):
        self.store.x("INSERT OR REPLACE INTO thermal_stops (job_id, n, last) VALUES (?,?,?)", (job_id, n, now))

    def _check_committed(self, r, result):
        """http 方式：worker 说成功了，要存储端确实收到了这个成品（大小一致）。"""
        rows = self.store.q("SELECT committed FROM grants WHERE worker_job_id=?", (r["worker_job_id"],))
        committed = [c for row in rows for c in json.loads(row["committed"])]
        if not result:
            return "worker 报成功但没有结果"
        for c in committed:
            if c["path"] == result["path"] and int(c["size_bytes"]) == int(result["size_bytes"]):
                return None
        return "worker 报成功，但存储端没有收到成品 %s" % result.get("path")

    def _map_result(self, result, worker):
        if not result:
            return None
        if self.workers[worker].storage == "http":
            back = lambda p: map_local(p, self.cfg["local_path_map"], to_local=False)  # noqa: E731
        else:
            pm = self.path_map(worker)
            back = lambda p: map_path(p, pm, "to_caller")  # noqa: E731
        out = copy.deepcopy(result)
        out["path"] = back(result["path"])
        if out["path"] is None:
            return None
        for sc in out.get("sidecars", []):
            sc["path"] = back(sc["path"])
            if sc["path"] is None:
                return None
        return out

    def _probe_remote(self, w, wid):
        """问 worker 这个派发在不在。返回 (结论, remote)：
        - ("present", job)：worker 有这个任务（GET 到了）；
        - ("cancelled", job)：GET 404 后补发的 DELETE 拿到了任务（旧提交刚好入队），已经叫它取消；
        - ("gone", None)：DELETE 回 404 fenced。worker 对未知 id 的 DELETE 会封住这个 id（之后同 id 的提交一律 409）
          再回 404 fenced，所以只有这个明确的封号确认才说明「还在路上的旧提交」不会在放行之后再入队；
          GET 的 404 不算数，DELETE 的普通 404 not_found（旧版 worker 不封号）也不算数；
        - ("unknown", None)：问不到（离线、超时、出错），或者 worker 只回了普通 404、没确认封号。"""
        if w is None:
            return "gone", None            # worker 已经从配置里去掉（人工处置的出口）
        try:
            return "present", w.client.get(wid)
        except tow_api.ClientError as e:
            if e.status != 404:
                return "unknown", None
        except (OSError, ValueError):
            return "unknown", None
        try:
            return "cancelled", w.client.cancel(wid)
        except tow_api.ClientError as e:
            if tow_api.is_fenced(e):
                return "gone", None
            self._note_unfenced(w.name, wid, e)
            return "unknown", None
        except (OSError, ValueError):
            return "unknown", None

    def _note_unfenced(self, name, wid, err):
        """worker 对 DELETE 回了普通 404（不是 404 fenced）：多半是还没升级的旧版 worker，它不封号，
        还在路上的旧提交之后仍可能入队，所以不能据此放行。每个任务只记一次日志，免得每轮刷屏。"""
        if not (isinstance(err, tow_api.ClientError) and err.status == 404):
            return
        key = (name, wid)
        if key in self._unfenced_logged:
            return
        self._unfenced_logged.add(key)
        tow_api.log("worker %s 对 DELETE %s 回了普通 404、没有确认封号（旧版 worker？）：保持待取消、不算空闲，"
                    "升级 worker 或按 SCHEDULER.md 人工处置" % (name, wid))

    def reconcile_pending(self, now):
        """没确认结果的派发记录（进程在派发途中退出、或派发后记账失败留下的）：逐条问 worker。
        - worker 有，任务还是这次派发（排队、编号一致、没被取消）→ 接管：记成 running，后面照常跟踪（包括已经跑完的）；
        - worker 有，但任务已经变了（被取消、重排）→ 还没结束的记成待取消；
        - worker 确认没有（DELETE 回 404 fenced，id 已被封住）→ 删记录、收回授权；
        - 问不到、或者只回了普通 404（没确认封号）→ 记成待取消（确认之前不算空闲），任务本身放回可派状态，收回授权。"""
        with self.store.lock:
            rows = [p for p in self.store.q("SELECT * FROM pending_dispatches") if p["worker_job_id"] not in self.inflight]
        for p in rows:
            wid, name = p["worker_job_id"], p["worker"]
            jobs = self.store.q("SELECT * FROM jobs WHERE id=?", (p["job_id"],))
            job = jobs[0] if jobs else None
            if job is not None and job["state"] in ACTIVE and job["worker_job_id"] == wid:
                self._drop_pending(wid)        # 结果其实已经记下了
                continue
            verdict, remote = self._probe_remote(self.workers.get(name), wid)
            adopted = False
            with self.store.lock:
                if verdict == "unknown":
                    self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (name, wid))
                    tow_api.log("派发 %s 结果不明（问不到 %s），记成待取消" % (wid, name))
                elif verdict == "present":
                    ts = tow_api.utc_now()
                    adopted = bool(self.store.x(
                        "UPDATE jobs SET state='running', assigned_to=?, worker_job_id=?, started_at=COALESCE(started_at, ?), "
                        "updated_at=?, last_seen=? WHERE id=? AND state='queued' AND dispatches=? AND cancel_requested=0",
                        (name, wid, ts, ts, now, p["job_id"], int(p["dispatch_n"]))))
                    if adopted:
                        self.store.x("UPDATE grants SET sent=1 WHERE worker_job_id=?", (wid,))
                        tow_api.log("接管没确认结果的派发 %s（%s）" % (wid, name))
                    elif (remote or {}).get("state") not in tow_api.TERMINAL_STATES:
                        self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (name, wid))
                elif verdict == "cancelled" and (remote or {}).get("state") not in tow_api.TERMINAL_STATES:
                    self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (name, wid))
                if not adopted:
                    self.store.x("UPDATE grants SET revoked=? WHERE worker_job_id=? AND revoked IS NULL", (time.time(), wid))
                self._drop_pending(wid)

    def _drop_pending(self, wid):
        self.store.x("DELETE FROM pending_dispatches WHERE worker_job_id=?", (wid,))

    def cancel_orphans(self, now=None):
        """待取消的旧任务：先发一次取消，之后用 GET 核对；worker 确认已到终态、或对 DELETE 回 404 fenced（id 已被封住）才移除。
        GET 的 404 不算数（旧提交可能还在路上），要再发一次 DELETE；DELETE 的普通 404（旧版 worker 不封号）也不算数。
        worker 取消时最多等 30 秒就返回，返回时可能还在跑，所以不能以「取消请求成功」为准。
        worker 已经从配置里去掉的直接移除（人工处置的出口，见 SCHEDULER.md）。"""
        now = now or time.time()
        for r in self.store.q("SELECT * FROM orphans"):
            key = (r["worker"], r["worker_job_id"])
            w = self.workers.get(r["worker"])
            if w is None:
                self.store.x("DELETE FROM orphans WHERE worker=? AND worker_job_id=?", key)
                self._cancel_sent.pop(key, None)
                continue
            try:
                sent = self._cancel_sent.get(key)
                if sent is None or now - sent >= float(self.cfg["orphan_recancel_s"]):
                    remote = w.client.cancel(r["worker_job_id"])
                    self._cancel_sent[key] = now     # 只在 worker 回应了取消之后才记
                else:
                    try:
                        remote = w.client.get(r["worker_job_id"])
                    except tow_api.ClientError as e:
                        if e.status != 404:
                            raise
                        remote = w.client.cancel(r["worker_job_id"])   # GET 404 → 用 DELETE 封住再确认
            except tow_api.ClientError as e:
                if not tow_api.is_fenced(e):
                    self._note_unfenced(r["worker"], r["worker_job_id"], e)
                    continue                          # 没确认封号（含旧版 worker 的普通 404）：下一轮再看
                remote = None                         # DELETE 404 fenced：没有这个任务，id 已被封住
            except (OSError, ValueError):
                continue
            if remote is not None and remote.get("state") not in tow_api.TERMINAL_STATES:
                continue                              # 还没停下，下一轮再看
            self.store.x("DELETE FROM orphans WHERE worker=? AND worker_job_id=?", key)
            self._cancel_sent.pop(key, None)
            self._unfenced_logged.discard(key)

    def dispatch(self, now):
        if self.drain is not None or self.cfg.get("paused") or not in_windows(self.cfg["dispatch_windows"], time.localtime(now)):
            return
        busy = {r["assigned_to"] for r in self.store.q("SELECT assigned_to FROM jobs WHERE state IN ('running','verifying')")}
        busy |= {r["worker"] for r in self.store.q("SELECT worker FROM orphans")}   # 有没取消掉的旧任务，先别派
        idle = [n for n, w in sorted(self.workers.items()) if w.enabled and w.healthy and w.accepting and n not in busy]
        if not idle:
            return
        # 挂起的任务不派（等人工放回）
        queued = self.store.q("SELECT * FROM jobs WHERE state='queued' AND not_before<=? "
                              "AND id NOT IN (SELECT job_id FROM holds) ORDER BY created_at", (now,))
        queued = sorted(queued, key=self._dispatch_key(queued))
        for r in queued:
            if not idle:
                return
            req = self._apply_hints(r["id"], json.loads(r["request"]))
            if not self._space_ok(r, req, now):
                continue
            excluded = json.loads(r["excluded"] or "[]")
            name = pick_worker(req["target"], idle, self.caps, excluded)
            if name is None:
                known = [self.caps[w] for w in self.workers if w in self.caps and self.workers[w].enabled]
                if known and all(tow_api.target_unsupported_reason(req["target"], c) for c in known):
                    self._fail_queued(r, "unsupported_target", "没有 worker 能做这个目标规格")
                continue
            outcome = self._send(r, req, name, now)
            if outcome == "drained":
                return
            if outcome in ("sent", "busy", "down"):
                idle.remove(name)

    def _dispatch_key(self, rows):
        """派单顺序：优先级高的先；同优先级里，被中止过的往后排（过热次数 + 电源 / 读数中止次数，少的先派），
        免得一部总是被打断的长片又抢回队首；再按提交时间。"""
        hot = {r["job_id"]: int(r["n"]) for r in self.store.q("SELECT job_id, n FROM thermal_stops")}
        power = {r["job_id"]: int(r["n"]) for r in self.store.q("SELECT job_id, n FROM power_aborts")}
        return lambda r: (-int(json.loads(r["request"]).get("priority", 0)), hot.get(r["id"], 0) + power.get(r["id"], 0), r["created_at"])

    def _space_ok(self, r, req, now):
        """成品目录剩余空间 ≥ space.min_free_bytes + 预估成品大小才派。预估按目标码率 × 原片时长（不看原片大小：
        目标码率可能比原片高，例如 15 Mbps 的原片转 35 Mbps，成品比原片大一倍多）；请求没给时长就按 unknown_duration_s 估。
        查不了（目录不可见）也不派，免得转了几个小时最后上传被拒。"""
        space = self.cfg.get("space") or {}
        need_free = int(space.get("min_free_bytes") or 0)
        if need_free <= 0:
            return True
        out_dir = map_local(req["output"].get("directory") or posixpath.dirname(req["source"]["path"]), self.cfg["local_path_map"])
        estimate = estimate_output(req, space)
        try:
            free = self.disk_usage(out_dir).free if out_dir else None
        except OSError as e:
            free, problem = None, "查不了剩余空间：%r" % e
        else:
            problem = None if free is not None else "成品目录映射不到本服务的挂载路径"
        if problem is None and free >= need_free + estimate:
            return True
        if problem is None:
            basis = "按片长 %d 秒" % int(req["source"]["duration_s"]) if req["source"].get("duration_s") \
                else "请求没给片长，按 %d 小时" % int(float(space.get("unknown_duration_s") or 14400.0) / 3600)
            problem = "剩余 %.1f GiB，要求 ≥ %.1f GiB（门槛）+ %.1f GiB（预估成品，%s × 目标码率）" % (
                free / 1024 ** 3, need_free / 1024 ** 3, estimate / 1024 ** 3, basis)
        last = self._space_logged.get(r["id"])
        if last is None or now - last >= float(self.cfg["space"].get("log_every_s") or 600):
            self._space_logged[r["id"]] = now
            tow_api.log("任务 %s 暂不派：%s（%s）" % (r["id"], problem, out_dir))
        return False

    def _http_request(self, r, req, wreq, name):
        """http 方式：生成授权，把请求改成 HTTP 源 + 上传。返回授权令牌，配置不对返回 None。"""
        files = self.cfg["files"]
        if not files.get("enabled") or not files.get("base_url"):
            self._fail_queued(r, "internal", "worker %s 是 http 存储方式，但调度服务没开文件端口（files）" % name)
            return None
        src = map_local(req["source"]["path"], self.cfg["local_path_map"])
        out_dir = map_local(req["output"].get("directory") or posixpath.dirname(req["source"]["path"]), self.cfg["local_path_map"])
        if src is None or out_dir is None:
            self._fail_queued(r, "path_not_mapped", "路径映射不到调度服务的挂载目录")
            return None
        subs = list_sidecars(src) if req["target"]["subtitles"]["mode"] != "drop" else []
        token = tow_files.new_token()
        self.store.x("INSERT INTO grants (token, job_id, worker_job_id, dispatch_n, source_path, out_dir, basename, subtitles, created) "
                     "VALUES (?,?,?,?,?,?,?,?,?)",
                     (token, r["id"], wreq["id"], int(r["dispatches"]) + 1, src, out_dir, req["output"]["basename"],
                      json.dumps(subs, ensure_ascii=False), time.time()))
        base = files["base_url"].rstrip("/") + "/files/v1/" + token + "/"
        source = {"uri": base + "source", "name": posixpath.basename(src)}
        if "size_bytes" in req["source"]:
            source["size_bytes"] = req["source"]["size_bytes"]
        if subs:
            source["external_subtitles"] = [{"name": posixpath.basename(p), "uri": "%ssub/%d" % (base, i)} for i, p in enumerate(subs)]
        wreq["source"] = source
        wreq["output"] = {"basename": req["output"]["basename"], "upload": {"url": base + "out/"}}
        return token

    def _send(self, r, req, name, now):
        # 派之前在库锁里再看一次 drain，同时登记「正在派」：drain 打开之后不会再开始新的派发，
        # 打开前已经开始的那一次算在 dispatching 里（不算空闲），派完变成 running 或回到排队
        # 派发记录同时写库（pending_dispatches）：进程在派发途中退出时，重启后据此向 worker 核对，核对完之前不算空闲
        wid = worker_job_id(r["id"], int(r["dispatches"]) + 1)
        with self.store.lock:
            if self.drain is not None:
                return "drained"
            self.store.x("INSERT OR REPLACE INTO pending_dispatches (worker_job_id, job_id, worker, dispatch_n, created) VALUES (?,?,?,?,?)",
                         (wid, r["id"], name, int(r["dispatches"]) + 1, time.time()))
            self.inflight.add(wid)
        recorded = False
        try:
            outcome = self._send_unlocked(r, req, name, now)
            recorded = True                   # 结果（running / 待取消 / 失败 / 没派出去）已经落库
            return outcome
        finally:
            with self.store.lock:
                self.inflight.discard(wid)
                if recorded:
                    self._drop_pending(wid)
                # 没落库（中途抛异常，例如 SQLite 写失败）：记录留着，下一轮 reconcile_pending 向 worker 核对，之前不算空闲

    def _send_unlocked(self, r, req, name, now):
        w = self.workers[name]
        wreq = copy.deepcopy(req)
        wreq["source"].pop("duration_s", None)      # 只给本服务估空间用，不转给 worker（旧版 worker 的 schema 不认识）
        n = int(r["dispatches"]) + 1
        wreq["id"] = worker_job_id(r["id"], n)
        token = None
        if w.storage == "http":
            token = self._http_request(r, req, wreq, name)
            if token is None:
                return "failed"
        else:
            pm = self.path_map(name)
            wreq["source"]["path"] = map_path(req["source"]["path"], pm, "to_worker")
            if req["output"].get("directory"):
                wreq["output"]["directory"] = map_path(req["output"]["directory"], pm, "to_worker")
            if wreq["source"]["path"] is None or wreq["output"].get("directory", "/") is None:
                self._fail_queued(r, "path_not_mapped", "路径映射不到 worker %s" % name)
                return "failed"
        self.store.x("UPDATE jobs SET dispatches=? WHERE id=?", (n, r["id"]))
        outcome = self._submit_to(w, r, wreq, name, now)
        if token:
            if outcome == "sent":
                self.store.x("UPDATE grants SET sent=1 WHERE token=?", (token,))
            else:
                self.store.x("UPDATE grants SET revoked=? WHERE token=?", (time.time(), token))
        return outcome

    def _submit_to(self, w, r, wreq, name, now):
        try:
            status, _ = w.client.submit(wreq)
        except tow_api.ClientError as e:
            if e.status == 503:
                w.accepting = False
                return "busy"
            if e.status == 409:
                return "retry"            # 下一轮用新的派发编号
            if e.status == 422:
                excluded = json.loads(r["excluded"] or "[]") + [name]
                self.store.x("UPDATE jobs SET excluded=? WHERE id=?", (json.dumps(excluded), r["id"]))
                return "retry"
            if e.status >= 500:
                # 服务端出错：不能确定 worker 没建这个任务，记成待取消（确认之前不算空闲）
                self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (name, wreq["id"]))
            self._fail_queued(r, e.code or "internal", "worker %s 拒绝：%s" % (name, (e.body or {}).get("error", {}).get("message")))
            return "failed"
        except (OSError, ValueError) as e:
            # 超时、断线：worker 可能已经收下了。任务留在排队里可以换机，worker 上那份记成待取消，确认之前不算空闲
            self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (name, wreq["id"]))
            w.healthy = w.accepting = False
            w.reasons = ["unreachable:%s" % type(e).__name__]
            return "down"
        ts = tow_api.utc_now()
        changed = self.store.x("UPDATE jobs SET state='running', assigned_to=?, worker_job_id=?, started_at=COALESCE(started_at, ?), "
                               "updated_at=?, last_seen=?, progress=? WHERE id=? AND state='queued'",
                               (name, wreq["id"], ts, ts, now, _j(tow_api.empty_progress()), r["id"]))
        if not changed:  # 派出去的同时被取消了
            self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (name, wreq["id"]))
        tow_api.log("任务 %s 派给 %s（%s）" % (r["id"], name, wreq["id"]))
        return "sent"

    def _fail_queued(self, r, code, message):
        ts = tow_api.utc_now()
        self.store.x("UPDATE jobs SET state='failed', finished_at=?, updated_at=?, error=? WHERE id=? AND state='queued'",
                     (ts, ts, _j({"code": code, "message": message, "retryable": False}), r["id"]))
        tow_api.log("任务 %s 失败：%s %s" % (r["id"], code, message))

    def prune(self, now):
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - float(self.cfg["retain_days"]) * 86400))
        self.store.x("DELETE FROM jobs WHERE state IN ('succeeded','failed','cancelled') AND updated_at < ?", (cutoff,))
        self.store.x("DELETE FROM fenced WHERE created < ?", (now - float(self.cfg["retain_days"]) * 86400,))
        self.store.x("DELETE FROM thermal_stops WHERE job_id NOT IN (SELECT id FROM jobs)")
        self.store.x("DELETE FROM power_aborts WHERE job_id NOT IN (SELECT id FROM jobs)")
        self.store.x("DELETE FROM holds WHERE job_id NOT IN (SELECT id FROM jobs WHERE state='queued')")
        self.store.x("DELETE FROM job_hints WHERE job_id NOT IN (SELECT id FROM jobs)")
        self._space_logged = {k: v for k, v in self._space_logged.items() if now - v < 86400}


def _dedupe(items):
    out = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def start(cfg, tokens=None, admin_tokens=None):
    sched = Scheduler(cfg)
    files = cfg["files"]
    if files.get("enabled"):
        sched.files_srv = tow_files.start_file_server(sched.grant_lookup, files["listen"], int(files["port"]),
                                                      on_commit=sched.grant_commit, space_margin=files["space_margin_bytes"],
                                                      publish_guard=sched.grant_publish_guard)
    sched.refresh_health(time.time(), force=True)
    threading.Thread(target=sched.run_forever, name="tow-dispatch", daemon=True).start()
    if any(w.metrics_url for w in sched.workers.values()):
        threading.Thread(target=sched.run_metrics, name="tow-metrics", daemon=True).start()
    if tokens is None:
        tokens = [tow_api.read_token(cfg.get("token_file"), cfg.get("token_env"))]
    if admin_tokens is None:
        admin = tow_api.read_optional_token(cfg.get("admin_token_file"), cfg.get("admin_token_env"))
        admin_tokens = [admin] if admin else []
    if not admin_tokens:
        tow_api.log("没有配置管理令牌（%s）：管理接口（drain）不开" % cfg.get("admin_token_env"))
    srv = tow_api.start_server(sched, cfg["listen"], int(cfg["port"]), tokens, admin_tokens=admin_tokens)
    return sched, srv


def main(argv=None):
    ap = argparse.ArgumentParser(description="转码服务接口 v1：k8s 调度服务")
    ap.add_argument("--config", default="/etc/tow/scheduler.json")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    sched, srv = start(cfg)
    tow_api.log("tow-scheduler 监听 %s:%d，worker：%s" % (cfg["listen"], srv.server_address[1], ", ".join(sched.workers)))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    # 不能无超时地 stop.wait()：信号被内核交给子线程时，Python 的处理函数要等主线程执行字节码才跑，
    # 主线程一直阻塞在锁上就永远收不到（M-770）。每秒醒一次，处理函数最多晚约 1 秒。
    while not stop.wait(1.0):
        pass
    sched.stop_event.set()
    sched.kick.set()
    srv.shutdown()
    if getattr(sched, "files_srv", None):
        sched.files_srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
