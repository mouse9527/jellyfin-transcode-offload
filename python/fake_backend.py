"""内存里的假后端：按接口 v1 的行为跑「假任务」，不碰文件。

用途：契约测试自检、调度服务测试里当假手机、插件 HTTP 客户端的契约测试（`python fake_backend.py --port N --token T`）。
任务按时间推进：queued -> running -> succeeded；输出名里带 "slow" 的任务跑 slow_s 秒，方便测取消。
"""

import argparse
import copy
import os
import posixpath
import threading
import time

import tow_api


def default_caps(instance="fake", max_concurrency=0):
    return {
        "api_version": tow_api.API_VERSION,
        "implementation": "tow-fake",
        "instance": instance,
        "healthy": True,
        "accepting": True,
        "health_reasons": [],
        "max_concurrency": max_concurrency,
        "running": 0,
        "queued": 0,
        "containers": ["mp4"],
        "video": [{
            "codec": "hevc", "profiles": ["main", "main10"], "max_level": "5.1",
            "max_width": 3840, "max_height": 2160, "dynamic_ranges": ["sdr", "hdr10"],
            "rate_controls": ["cbr", "vbr"], "max_bitrate_kbps": 40000,
        }],
        "audio": [{"codec": "aac", "max_channels": 6, "max_bitrate_kbps": 512}],
        "subtitle_modes": ["sidecar_text", "drop"],
        "storage": {"source": ["path", "http"], "output": ["path", "upload"]},
        "ffmpeg_version": None,
        "device": {"battery_temp_c": 36.5, "battery_level": 80, "charging": True, "cpu_temp_c": 48.0,
                   "thermal_status": 0, "throttle": "none", "updated_at": None},
    }


class FakeBackend:
    def __init__(self, instance="fake", run_s=0.3, slow_s=30.0, max_concurrency=0):
        self.instance = instance
        self.run_s = run_s
        self.slow_s = slow_s
        self.max_concurrency = max_concurrency  # 0 = 不限（排队）
        self.lock = threading.Lock()
        self.jobs = {}
        self.t0 = {}
        self.healthy = True
        self.accepting = True
        self.fail_next = None          # (code, retryable)：下一个提交的任务跑完时失败
        self.fail_plan = {}            # job_id -> (code, retryable)
        self.reject_next = None        # (status, code, retryable)：下一次提交直接拒绝
        self.submits = []              # 收到的请求（测试检查路径映射用）
        self.cancels = []
        self.fenced = set()            # DELETE 过但当时没有的 id：之后不许再提交（409）

    # ---------------------------------------------------------- 推进

    def _advance(self, job):
        if job["state"] in tow_api.TERMINAL_STATES:
            return
        started = self.t0[job["id"]]
        dur = self.slow_s if "slow" in job["request"]["output"]["basename"] else self.run_s
        elapsed = time.time() - started
        now = tow_api.utc_now()
        if elapsed < dur / 3:
            return
        if job["state"] == "queued":
            job["state"] = "running"
            job["started_at"] = now
            job["attempts"] = 1
            job["updated_at"] = now
        if elapsed < dur:
            job["progress"] = {"percent": round(100.0 * elapsed / dur, 1), "speed": 1.7,
                               "out_time_s": elapsed, "eta_s": max(0.0, dur - elapsed)}
            return
        job["finished_at"] = now
        job["updated_at"] = now
        plan = self.fail_plan.pop(job["id"], None)
        if plan:
            job["state"] = "failed"
            job["error"] = {"code": plan[0], "message": "假失败", "retryable": plan[1]}
            return
        job["state"] = "succeeded"
        job["progress"] = {"percent": 100.0, "speed": 1.7, "out_time_s": dur, "eta_s": 0.0}
        req = job["request"]
        src = req["source"].get("path")
        if req["output"].get("upload"):
            out_dir = "/uploaded"          # 假后端不真传；真实现返回存储端放好的路径
        else:
            out_dir = req["output"].get("directory") or (posixpath.dirname(src) if src else "/uploaded")
        v = req["target"]["video"]
        job["result"] = {
            "path": posixpath.join(out_dir, req["output"]["basename"] + ".mp4"),
            "size_bytes": 1234,
            "sidecars": [],
            "skipped_subtitles": [],
            "probe": {
                "container": "mov,mp4,m4a,3gp,3g2,mj2",
                "duration_s": 120.0,
                "size_bytes": 1234,
                "video": {"codec": v["codec"], "profile": "Main 10" if v["profile"] == "main10" else "Main",
                          "level": v["level"], "width": min(3840, v["max_width"]), "height": min(1608, v["max_height"]),
                          "pix_fmt": "yuv420p10le" if v["profile"] == "main10" else "yuv420p",
                          "color_transfer": "smpte2084" if v["dynamic_range"] == "hdr10" else "bt709",
                          "hdr10": v["dynamic_range"] == "hdr10", "bitrate_kbps": v["bitrate_kbps"]},
                "audio": [{"codec": "aac", "channels": req["target"]["audio"]["channels"], "language": "chi"}],
            },
        }

    def _active(self):
        return [j for j in self.jobs.values() if j["state"] not in tow_api.TERMINAL_STATES]

    # ---------------------------------------------------------- backend 接口

    def capabilities(self):
        with self.lock:
            for j in self.jobs.values():
                self._advance(j)
            caps = default_caps(self.instance, self.max_concurrency)
            active = self._active()
            busy = self.max_concurrency and len(active) >= self.max_concurrency
            caps["healthy"] = self.healthy
            caps["accepting"] = bool(self.healthy and self.accepting and not busy)
            reasons = []
            if not self.healthy:
                reasons.append("unhealthy")
            if busy:
                reasons.append("busy")
            if not self.accepting:
                reasons.append("paused")
            caps["health_reasons"] = reasons
            caps["running"] = sum(1 for j in active if j["state"] != "queued")
            caps["queued"] = sum(1 for j in active if j["state"] == "queued")
            return caps

    def submit(self, request):
        with self.lock:
            existing = self.jobs.get(request["id"])
            if existing is not None:
                if tow_api.same_request(existing["request"], request):
                    self._advance(existing)
                    return 200, copy.deepcopy(existing)
                raise tow_api.ApiError(409, "id_conflict", "id 已被另一份请求占用")
            if request["id"] in self.fenced:
                raise tow_api.ApiError(409, "id_conflict", "这个 id 已经被取消过，不能再提交")
            reason = tow_api.target_unsupported_reason(request["target"], default_caps())
            if reason:
                raise tow_api.ApiError(422, "unsupported_target", reason)
            if self.reject_next:
                status, code, retryable = self.reject_next
                self.reject_next = None
                raise tow_api.ApiError(status, code, "假拒绝", retryable)
            if not self.healthy:
                raise tow_api.ApiError(503, "unhealthy", "假后端不健康", True)
            for j in self.jobs.values():
                self._advance(j)
            if not self.accepting or (self.max_concurrency and len(self._active()) >= self.max_concurrency):
                raise tow_api.ApiError(503, "busy", "假后端忙", True)
            job = tow_api.new_job(copy.deepcopy(request), assigned_to=self.instance)
            self.jobs[job["id"]] = job
            self.t0[job["id"]] = time.time()
            self.submits.append(copy.deepcopy(request))
            if self.fail_next:
                self.fail_plan[job["id"]] = self.fail_next
                self.fail_next = None
            return 202, copy.deepcopy(job)

    def get_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            self._advance(job)
            return copy.deepcopy(job)

    def cancel_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                self.fenced.add(job_id)
                raise tow_api.fenced_error()
            self._advance(job)
            self.cancels.append(job_id)
            if job["state"] not in tow_api.TERMINAL_STATES:
                now = tow_api.utc_now()
                job["state"] = "cancelled"
                job["finished_at"] = now
                job["updated_at"] = now
                job["error"] = {"code": "cancelled", "message": "调用方取消", "retryable": False}
            return copy.deepcopy(job)


def main():
    ap = argparse.ArgumentParser(description="接口 v1 假后端（测试用）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--token", default=os.environ.get("TOW_FAKE_TOKEN", "fake-token"))
    ap.add_argument("--run-s", type=float, default=0.3)
    args = ap.parse_args()
    srv = tow_api.start_server(FakeBackend(run_s=args.run_s), args.host, args.port, [args.token])
    tow_api.log("fake backend listening on %s:%d" % srv.server_address[:2])
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
