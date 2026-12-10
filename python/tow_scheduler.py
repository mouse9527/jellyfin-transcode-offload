"""k8s 调度服务：接口 v1 的聚合实现（只用 Python 标准库）。

对调用方（Jellyfin 插件）它就是一个转码服务：收任务、排队；对内把任务派给手机 worker（同一个接口）。
- 每台手机并发 1：只把任务派给「健康、accepting、本服务没有派过活」的 worker；
- 健康检查：每 health_s 秒 GET /v1/capabilities；最后一次成功的能力声明存库，手机离线时也知道它能做什么；
- 重试：worker 报可重试的失败就换另一台重试；ffmpeg / 校验失败计次数（max_attempts），过热、让位、失联、重启不计；
- 单台离线降级：只剩一台时，被排除过的那台也可以接；两台都离线就排队等；
- 路径映射：调用方路径 <-> worker 路径，按最长前缀（ConfigMap 里的 path_map，可按 worker 覆盖）；
- 状态持久化在本地 SQLite（集群里是 local PV，不放 NAS）。

用法：python tow_scheduler.py --config /etc/tow/scheduler.json
"""

import argparse
import copy
import hashlib
import json
import os
import posixpath
import signal
import sqlite3
import sys
import threading
import time

import tow_api

DEFAULT_CONFIG = {
    "instance": "tow-scheduler",
    "listen": "0.0.0.0",
    "port": 8080,
    "token_env": "TOW_CALLER_TOKEN",
    "token_file": None,
    "db": "/state/scheduler.sqlite3",
    "workers": [],
    "path_map": [],
    "max_attempts": 3,
    "tick_s": 5.0,
    "health_s": 60.0,
    "lost_after_s": 900.0,
    "retry_backoff_s": 60.0,
    "dispatch_windows": [],
    "paused": False,
    "retain_days": 30,
    "http_timeout_s": 15.0,
}

# 这些失败是环境原因，不算这部片的重试次数
UNCOUNTED = {"thermal", "preempted", "worker_lost", "worker_restarted", "busy", "unhealthy", "output_busy", "no_space"}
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
CREATE TABLE IF NOT EXISTS orphans (
    worker TEXT NOT NULL,
    worker_job_id TEXT NOT NULL,
    PRIMARY KEY (worker, worker_job_id)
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

    # ---------------------------------------------------------- 路径

    def path_map(self, worker):
        spec = self.workers[worker].spec
        return spec.get("path_map") or self.cfg["path_map"]

    def mappable(self, path):
        return any(map_path(path, self.path_map(w), "to_worker") is not None for w in self.workers) if self.workers \
            else map_path(path, self.cfg["path_map"], "to_worker") is not None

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
            })
        counts = {r["state"]: r["n"] for r in self.store.q("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")}
        reasons = []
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
            "accepting": bool(self.workers),          # 调度服务总是排队接收；没有 worker 才不接
            "health_reasons": reasons,
            "max_concurrency": sum(1 for w in self.workers.values() if w.enabled),
            "running": counts.get("running", 0) + counts.get("verifying", 0),
            "queued": counts.get("queued", 0),
            "containers": sorted({c for k in known for c in k.get("containers", [])}),
            "video": _dedupe([v for k in known for v in k.get("video", [])]),
            "audio": _dedupe([a for k in known for a in k.get("audio", [])]),
            "subtitle_modes": sorted({m for k in known for m in k.get("subtitle_modes", [])}),
            "workers": workers,
        }

    def submit(self, request):
        rows = self.store.q("SELECT * FROM jobs WHERE id=?", (request["id"],))
        if rows:
            if tow_api.same_request(json.loads(rows[0]["request"]), request):
                return 200, row_to_job(rows[0])
            raise tow_api.ApiError(409, "id_conflict", "id 已被另一份请求占用")
        if not self.workers:
            raise tow_api.ApiError(503, "unhealthy", "没有配置 worker", True)
        for p in [request["source"]["path"]] + ([request["output"]["directory"]] if request["output"].get("directory") else []):
            if not self.mappable(p):
                raise tow_api.ApiError(400, "path_not_mapped", "路径不在映射表内：%s" % p)
        known = [self.caps[w] for w in self.workers if w in self.caps and self.workers[w].enabled]
        if known and all(tow_api.target_unsupported_reason(request["target"], c) for c in known):
            raise tow_api.ApiError(422, "unsupported_target", tow_api.target_unsupported_reason(request["target"], known[0]))
        now = tow_api.utc_now()
        try:
            self.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, progress) VALUES (?,?,?,?,?,?)",
                         (request["id"], json.dumps(request, ensure_ascii=False), "queued", now, now, _j(tow_api.empty_progress())))
        except sqlite3.IntegrityError:
            return self.submit(request)
        self.kick.set()
        return 202, self.get_job(request["id"])

    def get_job(self, job_id):
        rows = self.store.q("SELECT * FROM jobs WHERE id=?", (job_id,))
        return row_to_job(rows[0]) if rows else None

    def cancel_job(self, job_id):
        rows = self.store.q("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not rows:
            return None
        r = rows[0]
        if r["state"] in tow_api.TERMINAL_STATES:
            return row_to_job(r)
        self.store.x("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
        if r["state"] in ACTIVE and r["assigned_to"] in self.workers:
            try:
                self.workers[r["assigned_to"]].client.cancel(r["worker_job_id"])
            except (tow_api.ClientError, OSError) as e:
                if not (isinstance(e, tow_api.ClientError) and e.status == 404):
                    self.store.x("INSERT OR IGNORE INTO orphans VALUES (?,?)", (r["assigned_to"], r["worker_job_id"]))
        now = tow_api.utc_now()
        self.store.x("UPDATE jobs SET state='cancelled', updated_at=?, finished_at=?, error=? "
                     "WHERE id=? AND state NOT IN ('succeeded','failed','cancelled')",
                     (now, now, _j({"code": "cancelled", "message": "调用方取消", "retryable": False}), job_id))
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
        self.track(now)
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

    def _failed_remote(self, r, error, now):
        decision, attempts = failure_decision(error, int(r["attempts"]), int(self.cfg["max_attempts"]))
        ts = tow_api.utc_now()
        if decision == "fail":
            err = dict(error)
            if error.get("retryable"):
                err["message"] = "%s（已重试 %d 次）" % (error.get("message", ""), attempts)
                err["retryable"] = False
            self._guarded_update(r, "state='failed', attempts=?, finished_at=?, updated_at=?, error=?", (attempts, ts, ts, _j(err)))
            tow_api.log("任务 %s 失败：%s" % (r["id"], err.get("message")))
            return
        excluded = json.loads(r["excluded"] or "[]")
        if r["assigned_to"] and r["assigned_to"] not in excluded:
            excluded.append(r["assigned_to"])
        self._guarded_update(r, "state='queued', attempts=?, assigned_to=NULL, worker_job_id=NULL, updated_at=?, error=?, "
                                "excluded=?, not_before=?, last_seen=NULL",
                             (attempts, ts, _j(error), json.dumps(excluded), now + float(self.cfg["retry_backoff_s"])))
        tow_api.log("任务 %s 在 %s 上失败（%s），重新排队" % (r["id"], r["assigned_to"], error.get("code")))

    def _map_result(self, result, worker):
        if not result:
            return None
        pm = self.path_map(worker)
        out = copy.deepcopy(result)
        out["path"] = map_path(result["path"], pm, "to_caller")
        if out["path"] is None:
            return None
        for sc in out.get("sidecars", []):
            sc["path"] = map_path(sc["path"], pm, "to_caller")
            if sc["path"] is None:
                return None
        return out

    def cancel_orphans(self):
        for r in self.store.q("SELECT * FROM orphans"):
            w = self.workers.get(r["worker"])
            if w is None:
                self.store.x("DELETE FROM orphans WHERE worker=? AND worker_job_id=?", (r["worker"], r["worker_job_id"]))
                continue
            try:
                w.client.cancel(r["worker_job_id"])
            except tow_api.ClientError as e:
                if e.status != 404:
                    continue
            except (OSError, ValueError):
                continue
            self.store.x("DELETE FROM orphans WHERE worker=? AND worker_job_id=?", (r["worker"], r["worker_job_id"]))

    def dispatch(self, now):
        if self.cfg.get("paused") or not in_windows(self.cfg["dispatch_windows"], time.localtime(now)):
            return
        busy = {r["assigned_to"] for r in self.store.q("SELECT assigned_to FROM jobs WHERE state IN ('running','verifying')")}
        busy |= {r["worker"] for r in self.store.q("SELECT worker FROM orphans")}   # 有没取消掉的旧任务，先别派
        idle = [n for n, w in sorted(self.workers.items()) if w.enabled and w.healthy and w.accepting and n not in busy]
        if not idle:
            return
        queued = self.store.q("SELECT * FROM jobs WHERE state='queued' AND not_before<=? ORDER BY created_at", (now,))
        queued = sorted(queued, key=lambda r: (-int(json.loads(r["request"]).get("priority", 0)), r["created_at"]))
        for r in queued:
            if not idle:
                return
            req = json.loads(r["request"])
            excluded = json.loads(r["excluded"] or "[]")
            name = pick_worker(req["target"], idle, self.caps, excluded)
            if name is None:
                known = [self.caps[w] for w in self.workers if w in self.caps and self.workers[w].enabled]
                if known and all(tow_api.target_unsupported_reason(req["target"], c) for c in known):
                    self._fail_queued(r, "unsupported_target", "没有 worker 能做这个目标规格")
                continue
            outcome = self._send(r, req, name, now)
            if outcome in ("sent", "busy", "down"):
                idle.remove(name)

    def _send(self, r, req, name, now):
        w = self.workers[name]
        pm = self.path_map(name)
        wreq = copy.deepcopy(req)
        n = int(r["dispatches"]) + 1
        wreq["id"] = worker_job_id(r["id"], n)
        wreq["source"]["path"] = map_path(req["source"]["path"], pm, "to_worker")
        if req["output"].get("directory"):
            wreq["output"]["directory"] = map_path(req["output"]["directory"], pm, "to_worker")
        if wreq["source"]["path"] is None or wreq["output"].get("directory", "/") is None:
            self._fail_queued(r, "path_not_mapped", "路径映射不到 worker %s" % name)
            return "failed"
        self.store.x("UPDATE jobs SET dispatches=? WHERE id=?", (n, r["id"]))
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
            self._fail_queued(r, e.code or "internal", "worker %s 拒绝：%s" % (name, (e.body or {}).get("error", {}).get("message")))
            return "failed"
        except (OSError, ValueError) as e:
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


def _dedupe(items):
    out = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def start(cfg, tokens=None):
    sched = Scheduler(cfg)
    sched.refresh_health(time.time(), force=True)
    threading.Thread(target=sched.run_forever, name="tow-dispatch", daemon=True).start()
    if tokens is None:
        tokens = [tow_api.read_token(cfg.get("token_file"), cfg.get("token_env"))]
    srv = tow_api.start_server(sched, cfg["listen"], int(cfg["port"]), tokens)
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
    stop.wait()
    sched.stop_event.set()
    sched.kick.set()
    srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
