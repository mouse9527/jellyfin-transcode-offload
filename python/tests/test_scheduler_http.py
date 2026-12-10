"""调度服务 + http 存储方式的 worker：一次性授权、原片 HTTP 源、外挂字幕、成品上传落盘、授权收回、没收到成品不认成功。"""

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

import fake_backend
import scheduler_fixture as sf
import tow_files
import tow_scheduler

TERMINAL = ("succeeded", "failed", "cancelled")
SOURCE_BYTES = b"fake-mkv-" * 4096


class UploadingFake(fake_backend.FakeBackend):
    """会真的走存储协议的假手机：收到任务就从 HTTP 源读原片和字幕，再把成品和字幕传回去；传完才报成功。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.skip_upload = False
        self.uploaded = {}       # job_id -> 存储端返回的 {"path","size_bytes"}
        self.fetched = {}        # job_id -> 读到的原片字节
        self.errors = []
        self.cancel_gate = None    # threading.Event：设了就让取消 RPC 卡住，直到它被 set
        self.cancel_entered = threading.Event()

    def cancel_job(self, job_id):
        if self.cancel_gate is not None:
            self.cancel_entered.set()
            self.cancel_gate.wait(10)
        return super().cancel_job(job_id)

    def submit(self, request):
        status, job = super().submit(request)
        if status == 202 and request["output"].get("upload") and not self.skip_upload:
            threading.Thread(target=self._transfer, args=(request,), daemon=True).start()
        return status, job

    def _transfer(self, req):
        try:
            tmp = tempfile.mkdtemp(prefix="fake-%s-" % self.instance)
            src = os.path.join(tmp, "src")
            tow_files.download(req["source"]["uri"], src)
            with open(src, "rb") as f:
                fetched = f.read()
            base = req["output"]["upload"]["url"]
            outputs = []
            for sub in req["source"].get("external_subtitles", []):
                lang = sub["name"].rsplit(".", 2)[-2]
                p = os.path.join(tmp, "%s.%s.srt" % (req["output"]["basename"], lang))
                tow_files.download(sub["uri"], p)
                outputs.append(p)
            main = os.path.join(tmp, req["output"]["basename"] + ".mp4")
            with open(main, "wb") as f:
                f.write(b"encoded:" + fetched[:100])
            outputs.append(main)
            res = None
            for p in outputs:
                res = tow_files.upload(tow_files.join(base, os.path.basename(p)), p, sha256=tow_files.sha256_file(p))
            with self.lock:
                self.fetched[req["id"]] = fetched
                self.uploaded[req["id"]] = res
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception as e:  # noqa: BLE001 - 测试里记下来给断言看
            self.errors.append(repr(e))

    def _advance(self, job):
        up = job["request"]["output"].get("upload")
        if up and not self.skip_upload and job["id"] not in self.uploaded:
            return                          # 还在传，先不推进
        super()._advance(job)
        if up and job["state"] == "succeeded" and job["id"] in self.uploaded:
            job["result"]["path"] = self.uploaded[job["id"]]["path"]
            job["result"]["size_bytes"] = self.uploaded[job["id"]]["size_bytes"]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Pure(unittest.TestCase):
    def test_map_local(self):
        m = [{"caller": "/media/videostation", "local": "/data/VideoStation"}]
        self.assertEqual(tow_scheduler.map_local("/media/videostation/Movie/a.mkv", m), "/data/VideoStation/Movie/a.mkv")
        self.assertEqual(tow_scheduler.map_local("/data/VideoStation/Movie/a.mp4", m, to_local=False), "/media/videostation/Movie/a.mp4")
        self.assertIsNone(tow_scheduler.map_local("/other/a.mkv", m))
        self.assertEqual(tow_scheduler.map_local("/x/a.mkv", []), "/x/a.mkv")

    def test_list_sidecars(self):
        names = ["A.mkv", "A.chs.srt", "A.eng.ASS", "A.nfo", "AB.chs.srt", "A.mp4", "A - 2160p.mp4"]
        got = tow_scheduler.list_sidecars("/m/A.mkv", listdir=lambda d: names)
        self.assertEqual(got, ["/m/A.chs.srt", "/m/A.eng.ASS"])
        self.assertEqual(tow_scheduler.list_sidecars("/m/A.mkv", listdir=lambda d: (_ for _ in ()).throw(OSError())), [])


class HttpWorkers(unittest.TestCase):
    def setUp(self):
        self.port = free_port()
        self.base = "http://127.0.0.1:%d" % self.port
        self.media = None
        self.env = sf.Env(
            fake_cls=UploadingFake, worker_extra={"storage": "http"},
            files={"enabled": True, "listen": "127.0.0.1", "port": self.port, "base_url": self.base, "space_margin_bytes": 0},
            local_path_map=[{"caller": "/media/videostation", "local": "__MEDIA__"}],
        )
        # 媒体目录要在 Env 建好 tmp 之后才知道，改配置里的映射（调度服务读 self.cfg，同一个 dict）
        self.media = os.path.join(self.env.tmp, "media")
        self.env.sched.cfg["local_path_map"] = [{"caller": "/media/videostation", "local": self.media}]
        self.movie = os.path.join(self.media, "Movie", "A (2020)")
        os.makedirs(self.movie)
        with open(os.path.join(self.movie, "A (2020).mkv"), "wb") as f:
            f.write(SOURCE_BYTES)
        with open(os.path.join(self.movie, "A (2020).chs.srt"), "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\n你好\n")
        self.assertTrue(tow_files.wait_port("127.0.0.1", self.port))

    def tearDown(self):
        self.env.cleanup()

    def submit(self, req):
        status, job = self.env.client.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, job)
        return job

    def done(self, job_id, timeout=15.0):
        return self.env.wait(job_id, lambda j: j["state"] in TERMINAL, timeout)

    def fakes(self):
        return list(self.env.fakes.values())

    def test_roundtrip(self):
        self.submit(sf.request("h-1"))
        job = self.done("h-1")
        self.assertEqual(job["state"], "succeeded", (job, [f.errors for f in self.fakes()]))
        sent = [s for f in self.fakes() for s in f.submits][0]
        self.assertNotIn("path", sent["source"])
        self.assertTrue(sent["source"]["uri"].startswith(self.base + "/files/v1/"), sent)
        self.assertTrue(sent["source"]["uri"].endswith("/source"))
        self.assertEqual(sent["source"]["name"], "A (2020).mkv")
        self.assertEqual([s["name"] for s in sent["source"]["external_subtitles"]], ["A (2020).chs.srt"])
        self.assertNotIn("directory", sent["output"])
        self.assertTrue(sent["output"]["upload"]["url"].endswith("/out/"))
        worker = self.env.fakes[job["assigned_to"]]
        self.assertEqual(worker.fetched["h-1.d1"], SOURCE_BYTES)
        # 结果路径是调用方路径，文件真的落在原片目录
        self.assertEqual(job["result"]["path"], "/media/videostation/Movie/A (2020)/A (2020) - 2160p HEVC HDR10.mp4")
        local = os.path.join(self.movie, "A (2020) - 2160p HEVC HDR10.mp4")
        with open(local, "rb") as f:
            self.assertEqual(f.read(), b"encoded:" + SOURCE_BYTES[:100])
        self.assertTrue(os.path.exists(os.path.join(self.movie, "A (2020) - 2160p HEVC HDR10.chs.srt")))
        self.assertEqual([n for n in os.listdir(self.movie) if n.startswith(".")], [])
        # 派发结束后授权收回
        out_url = sent["output"]["upload"]["url"] + "x.mp4"
        deadline = time.time() + 5
        while time.time() < deadline and tow_files.probe_out(out_url) != "unknown_grant":
            time.sleep(0.05)
        self.assertEqual(tow_files.probe_out(out_url), "unknown_grant")

    def test_success_without_upload_is_not_success(self):
        for f in self.fakes():
            f.skip_upload = True
        self.submit(sf.request("h-2"))
        job = self.env.wait("h-2", lambda j: (j.get("error") or {}).get("code") == "upload_failed")
        self.assertNotEqual(job["state"], "succeeded")
        self.env.client.cancel("h-2")

    def _running_upload_url(self, job_id):
        for f in self.fakes():
            f.skip_upload = True          # 假手机不自己传，测试手动传
        self.submit(sf.request(job_id, slow=True))
        self.env.wait(job_id, lambda j: j["state"] == "running")
        sent = [s for f in self.fakes() for s in f.submits][-1]
        return sent

    def _tmpfile(self, size=1000):
        p = os.path.join(self.env.tmp, "up-%s.bin" % tow_files.new_token()[:8])
        with open(p, "wb") as f:
            f.write(os.urandom(size))
        return p

    def test_cancelled_dispatch_cannot_publish(self):
        sent = self._running_upload_url("h-5")
        base = sent["output"]["upload"]["url"]
        sub = sent["output"]["basename"] + ".chs.srt"
        # 派发还在跑：能传
        tow_files.upload(tow_files.join(base, sub), self._tmpfile(100))
        self.assertTrue(os.path.exists(os.path.join(self.movie, sub)))
        # 取消后：旧的上传地址立即失效（不等下一轮收回），不发布、不登记、不留临时文件
        self.env.client.cancel("h-5")
        main = sent["output"]["basename"] + ".mp4"
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.upload(tow_files.join(base, main), self._tmpfile())
        self.assertFalse(cm.exception.retryable)
        self.assertFalse(os.path.exists(os.path.join(self.movie, main)))
        self.assertEqual([n for n in os.listdir(self.movie) if n.startswith(".")], [])
        self.assertEqual(tow_files.probe_out(tow_files.join(base, main)), "unknown_grant")
        committed = [c["name"] for row in self.env.sched.store.q("SELECT committed FROM grants") for c in json.loads(row["committed"])]
        self.assertEqual(committed, [sub])

    def test_no_publish_while_cancel_rpc_is_pending(self):
        # 调用方已经取消、调度服务还在等手机的取消 RPC（任务仍是 running）：旧上传也不能发布、不能登记
        sent = self._running_upload_url("h-8")
        base = sent["output"]["upload"]["url"]
        gate = threading.Event()
        for f in self.fakes():
            f.cancel_gate = gate
        t = threading.Thread(target=lambda: self.env.client.cancel("h-8"), daemon=True)
        t.start()
        try:
            self.assertTrue(any(f.cancel_entered.wait(5) for f in self.fakes() if f.submits))
            self.assertEqual(self.env.client.get("h-8")["state"], "running", "取消 RPC 还没返回")
            main = sent["output"]["basename"] + ".mp4"
            with self.assertRaises(tow_files.TransferError) as cm:
                tow_files.upload(tow_files.join(base, main), self._tmpfile())
            self.assertFalse(cm.exception.retryable)
            self.assertFalse(os.path.exists(os.path.join(self.movie, main)))
            self.assertEqual([n for n in os.listdir(self.movie) if n.startswith(".")], [])
            committed = [c for row in self.env.sched.store.q("SELECT committed FROM grants") for c in json.loads(row["committed"])]
            self.assertEqual(committed, [])
            token = sent["source"]["uri"].split("/files/v1/")[1].split("/")[0]
            with self.assertRaises(tow_files.GrantRevoked):
                with self.env.sched.grant_publish_guard(token):
                    pass
        finally:
            gate.set()
            t.join(10)
        self.assertEqual(self.env.client.get("h-8")["state"], "cancelled")

    def test_requeued_dispatch_cannot_publish(self):
        sent = self._running_upload_url("h-6")
        base = sent["output"]["upload"]["url"]
        # 模拟失联换机：任务回到 queued、worker_job_id 清空（和 _failed_remote 的重排一样）
        self.env.sched.store.x("UPDATE jobs SET state='queued', worker_job_id=NULL, assigned_to=NULL, not_before=? WHERE id='h-6'",
                               (time.time() + 3600,))
        main = sent["output"]["basename"] + ".mp4"
        with self.assertRaises(tow_files.TransferError):
            tow_files.upload(tow_files.join(base, main), self._tmpfile())
        self.assertFalse(os.path.exists(os.path.join(self.movie, main)))
        self.env.client.cancel("h-6")

    def test_publish_waits_for_revocation_lock(self):
        # 发布在库锁里做：撤销（改任务状态）拿不到锁就得等发布做完，反之亦然
        sent = self._running_upload_url("h-7")
        token = sent["source"]["uri"].split("/files/v1/")[1].split("/")[0]
        done = []
        with self.env.sched.grant_publish_guard(token):
            t = threading.Thread(target=lambda: done.append(self.env.sched.store.x(
                "UPDATE jobs SET state='cancelled' WHERE id='h-7'")))
            t.start()
            t.join(0.3)
            self.assertEqual(done, [], "撤销要等发布做完")
        t.join(5)
        self.assertEqual(done, [1])
        with self.assertRaises(tow_files.GrantRevoked):
            with self.env.sched.grant_publish_guard(token):
                pass

    def test_caller_cannot_choose_storage(self):
        req = sf.request("h-3")
        req["source"] = {"uri": "http://example.invalid/a.mkv", "name": "a.mkv"}
        status, body = self.env.client.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 422, body)
        req = sf.request("h-4")
        req["output"]["upload"] = {"url": "http://example.invalid/out/"}
        status, body = self.env.client.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 422, body)

    def test_caps_forward_device(self):
        caps = self.env.client.capabilities()
        self.assertEqual(caps["storage"], {"source": ["path"], "output": ["path"]})
        self.assertEqual(len(caps["workers"]), 2)
        for w in caps["workers"]:
            self.assertEqual(w["device"]["battery_temp_c"], 36.5)
            self.assertIn("ffmpeg_version", w)


class StorageMismatch(unittest.TestCase):
    def test_worker_without_http_is_unhealthy(self):
        class PathOnly(fake_backend.FakeBackend):
            def capabilities(self):
                caps = super().capabilities()
                caps["storage"] = {"source": ["path"], "output": ["path"]}
                return caps

        env = sf.Env(n_workers=1, fake_cls=PathOnly, worker_extra={"storage": "http"})
        try:
            deadline = time.time() + 5
            caps = env.client.capabilities()
            while time.time() < deadline and "storage_mismatch:http" not in caps["workers"][0]["health_reasons"]:
                time.sleep(0.05)
                caps = env.client.capabilities()
            w = caps["workers"][0]
            self.assertFalse(w["healthy"])
            self.assertIn("storage_mismatch:http", w["health_reasons"])
        finally:
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
