"""HTTP 存储后端：原片从 HTTP 源读、成品本地写好校验后上传（tow_files 存储协议），手机不挂 NAS。"""

import os
import time
import unittest

import tow_api
import tow_files
import tow_worker
import worker_fixture

TOKEN = "t"


class HttpStorage(unittest.TestCase):
    def setUp(self):
        self.env = worker_fixture.Env(allowed_roots=[], storage={"http": True})
        self.out = os.path.join(self.env.tmp, "nas-out")
        os.makedirs(self.out)
        self.grants = {}
        self.files = tow_files.start_file_server(self.grants.get, "127.0.0.1", 0, space_margin=0)
        self.fbase = "http://127.0.0.1:%d/files/v1/" % self.files.server_address[1]
        self.worker, self.srv = tow_worker.start(self.env.cfg, tokens=[TOKEN])
        self.c = tow_api.Client("http://127.0.0.1:%d" % self.srv.server_address[1], TOKEN)

    def tearDown(self):
        with self.worker.lock:
            self.worker.stopping = True
            for jid in list(self.worker.jobs):
                self.worker.cancel_flags[jid] = True
            self.worker.wake.notify_all()
        self.srv.shutdown()
        self.srv.server_close()
        self.files.shutdown()
        self.files.server_close()
        self.env.cleanup()

    def request(self, job_id, name="A (2020)", probe=None, sidecar=None, slow=False):
        name = name + (" slow" if slow else "")
        extra = [(name + ".zh.srt", sidecar)] if sidecar else []
        src = self.env.add_source("nas/%s/%s.mkv" % (name, name), probe, extra)
        token = tow_files.new_token()
        basename = name + " - 2160p HEVC HDR10"
        subs = [os.path.join(os.path.dirname(src), n) for n, _ in extra]
        self.grants[token] = {"source_path": src, "out_dir": self.out, "basename": basename, "subtitles": subs}
        req = worker_fixture.hdr_request(job_id, "/x", basename)
        req["source"] = {"uri": self.fbase + token + "/source", "name": os.path.basename(src),
                         "size_bytes": os.path.getsize(src),
                         "external_subtitles": [{"name": os.path.basename(p), "uri": "%s%s/sub/%d" % (self.fbase, token, i)}
                                                for i, p in enumerate(subs)]}
        req["output"] = {"basename": basename, "upload": {"url": self.fbase + token + "/out/"}}
        return req, token

    def wait(self, job_id, states=tow_api.TERMINAL_STATES, timeout=20):
        deadline = time.time() + timeout
        job = None
        while time.time() < deadline:
            job = self.c.get(job_id)
            if job["state"] in states:
                return job
            time.sleep(0.05)
        self.fail("timeout, last=%s" % job)

    def staging(self):
        d = self.env.cfg["storage"]["staging_dir"]
        return os.listdir(d) if os.path.isdir(d) else []

    def test_capabilities(self):
        caps = self.c.capabilities()
        self.assertTrue(caps["healthy"], caps)
        self.assertEqual(caps["storage"], {"source": ["http"], "output": ["upload"]})

    def test_round_trip(self):
        req, _ = self.request("h-1", probe=worker_fixture.source_probe(subs=[("subrip", "chi", False)]),
                              sidecar="1\n00:00:01,000 --> 00:00:02,000\n你好\n")
        status, body = self.c.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, body)
        done = self.wait("h-1")
        self.assertEqual(done["state"], "succeeded", done)
        names = sorted(os.listdir(self.out))
        base = "A (2020) - 2160p HEVC HDR10"
        self.assertEqual(names, sorted([base + ".mp4", base + ".chi.srt", base + ".zh.srt"]))
        self.assertEqual(done["result"]["path"], os.path.join(self.out, base + ".mp4"))
        self.assertEqual({os.path.dirname(s["path"]) for s in done["result"]["sidecars"]}, {self.out})
        self.assertEqual(done["progress"]["upload_percent"], 100.0)
        self.assertEqual(self.staging(), [], "传完删暂存")
        # ffmpeg 直接读 URL，带断线重连参数
        args = self.env.ffmpeg_calls()[-1]
        self.assertTrue(args[args.index("-i") + 1].startswith("http://"))
        self.assertIn("-reconnect", args)

    def test_existing_output_fails_before_encoding(self):
        req, _ = self.request("h-2")
        open(os.path.join(self.out, req["output"]["basename"] + ".mp4"), "w").close()
        self.c.call("POST", "/v1/jobs", req)
        done = self.wait("h-2")
        self.assertEqual((done["error"]["code"], done["error"]["retryable"]), ("output_exists", False))
        self.assertEqual(self.env.ffmpeg_calls(), [])

    def test_revoked_grant_fails_without_retry(self):
        req, token = self.request("h-3", slow=True)
        self.env.set_ctl(slow_seconds=1.0)
        self.c.call("POST", "/v1/jobs", req)
        self.wait("h-3", ("running",))
        self.grants.pop(token)
        done = self.wait("h-3")
        self.assertEqual(done["state"], "failed", done)
        self.assertFalse(done["error"]["retryable"])
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual(self.staging(), [])

    def test_missing_source(self):
        req, token = self.request("h-4")
        os.remove(self.grants[token]["source_path"])
        self.c.call("POST", "/v1/jobs", req)
        done = self.wait("h-4")
        self.assertEqual((done["error"]["code"], done["error"]["retryable"]), ("source_missing", False))

    def test_cancel_cleans_staging(self):
        req, _ = self.request("h-5", slow=True)
        self.c.call("POST", "/v1/jobs", req)
        self.wait("h-5", ("running",))
        self.assertEqual(self.c.cancel("h-5")["state"], "cancelled")
        self.assertEqual(self.staging(), [])

    def test_path_requests_rejected_without_roots(self):
        src = self.env.add_source("nas/B/B.mkv")
        status, body = self.c.call("POST", "/v1/jobs", worker_fixture.hdr_request("h-6", src, "B - x"))
        self.assertEqual(status, 422, body)

    def test_http_source_needs_upload_or_directory(self):
        req, _ = self.request("h-7")
        del req["output"]["upload"]
        status, body = self.c.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 422, body)   # 没有 allowed_roots，不能直接写目录


if __name__ == "__main__":
    unittest.main()
