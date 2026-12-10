"""调度服务测试环境：两台假手机（FakeBackend，并发 1）+ 调度服务。"""

import os
import shutil
import tempfile
import time

import fake_backend
import tow_api
import tow_scheduler

CALLER_TOKEN = "caller-token"
ADMIN_TOKEN = "admin-token"
WORKER_TOKEN = "worker-token"
PATH_MAP = [{"caller": "/media/videostation", "worker": "/mnt/nas/VideoStation"}]


class Env:
    def __init__(self, n_workers=2, run_s=0.3, fake_cls=None, worker_extra=None, admin=True, **cfg_over):
        self.admin_tokens = [ADMIN_TOKEN] if admin else []
        self.tmp = tempfile.mkdtemp(prefix="tow-sched-")
        self.fakes = {}
        self.fake_srv = {}
        workers = []
        for i in range(n_workers):
            name = "phone-%s" % "abcdefgh"[i]
            fb = (fake_cls or fake_backend.FakeBackend)(instance=name, run_s=run_s, slow_s=30.0, max_concurrency=1)
            srv = tow_api.start_server(fb, "127.0.0.1", 0, [WORKER_TOKEN])
            self.fakes[name] = fb
            self.fake_srv[name] = srv
            spec = {"name": name, "url": "http://127.0.0.1:%d" % srv.server_address[1], "token": WORKER_TOKEN}
            spec.update(worker_extra or {})
            workers.append(spec)
        self.cfg = tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, {
            "listen": "127.0.0.1", "port": 0, "db": os.path.join(self.tmp, "s.sqlite3"),
            "workers": workers, "path_map": PATH_MAP, "tick_s": 0.05, "health_s": 0.1,
            "retry_backoff_s": 0, "lost_after_s": 1.0, "http_timeout_s": 2.0,
        })
        self.cfg = tow_scheduler.merge(self.cfg, cfg_over)
        self.start()

    def start(self):
        self.sched, self.srv = tow_scheduler.start(self.cfg, tokens=[CALLER_TOKEN], admin_tokens=self.admin_tokens)
        self.base_url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.client = tow_api.Client(self.base_url, CALLER_TOKEN)
        self.admin = tow_api.Client(self.base_url, ADMIN_TOKEN)

    def stop_scheduler(self):
        self.sched.stop_event.set()
        self.sched.kick.set()
        self.srv.shutdown()
        self.srv.server_close()
        files_srv = getattr(self.sched, "files_srv", None)
        if files_srv:
            files_srv.shutdown()
            files_srv.server_close()

    def stop_fake(self, name):
        srv = self.fake_srv.pop(name, None)
        if srv:
            srv.shutdown()
            srv.server_close()

    def cleanup(self):
        self.stop_scheduler()
        for name in list(self.fake_srv):
            self.stop_fake(name)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def wait(self, job_id, pred, timeout=15.0):
        deadline = time.time() + timeout
        job = None
        while time.time() < deadline:
            job = self.client.get(job_id)
            if pred(job):
                return job
            time.sleep(0.05)
        raise AssertionError("timeout waiting for %s; last=%s" % (job_id, job))


def request(job_id, name="A (2020)", slow=False, priority=None):
    req = {
        "id": job_id,
        "source": {"path": "/media/videostation/Movie/%s/%s.mkv" % (name, name)},
        "output": {"basename": "%s - 2160p HEVC HDR10%s" % (name, " slow" if slow else "")},
        "target": {
            "container": "mp4",
            "video": {"codec": "hevc", "profile": "main10", "level": "5.1", "max_width": 3840, "max_height": 2160,
                      "dynamic_range": "hdr10", "rate_control": "cbr", "bitrate_kbps": 35000},
            "audio": {"codec": "aac", "channels": 6, "bitrate_kbps": 384},
            "subtitles": {"mode": "sidecar_text"},
        },
    }
    if priority is not None:
        req["priority"] = priority
    return req
