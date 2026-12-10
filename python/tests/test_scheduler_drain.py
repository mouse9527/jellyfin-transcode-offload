"""调度服务 drain（暂停接单，M-747）：拒绝新提交、不派单、跑着的不受影响、重启后保持、空闲判断、管理令牌。"""

import json
import os
import threading
import time
import types
import unittest
import urllib.error
import urllib.request

import fake_backend
import scheduler_fixture as sf
import tow_api
import tow_scheduler

TERMINAL = ("succeeded", "failed", "cancelled")
SCHEMA = tow_api.Schema()


def _wait(pred, timeout=10.0, what="条件"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.03)
    raise AssertionError("等不到%s" % what)


class BlockingFake(fake_backend.FakeBackend):
    """提交卡在 gate 上，模拟「已经决定派、worker 还没回应」。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.gate = None
        self.entered = threading.Event()

    def submit(self, request):
        if self.gate is not None:
            self.entered.set()
            self.gate.wait(10)
        return super().submit(request)


class DrainBase(unittest.TestCase):
    env_kw = {}

    def setUp(self):
        self.env = sf.Env(**self.env_kw)

    def tearDown(self):
        self.env.cleanup()

    def submit(self, req, want=202):
        status, job = self.env.client.call("POST", "/v1/jobs", req)
        self.assertEqual(status, want, job)
        return job

    def status(self):
        st = self.env.admin.drain_status()
        self.assertEqual(SCHEMA.validate(st, "DrainStatus"), [], st)
        return st

    def fake_submits(self):
        return sum(len(f.submits) for f in self.env.fakes.values())


class Rejects(DrainBase):
    def test_new_submit_rejected_with_retryable_503_and_retry_after(self):
        self.env.admin.drain("M-724 批 D")
        req = sf.request("rej-1")
        r = urllib.request.Request(self.env.base_url + "/v1/jobs", data=json.dumps(req).encode(), method="POST",
                                   headers={"Authorization": "Bearer " + sf.CALLER_TOKEN, "Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=5)
        self.assertEqual(cm.exception.code, 503)
        self.assertEqual(cm.exception.headers.get("Retry-After"), "600")
        body = json.loads(cm.exception.read().decode())
        self.assertEqual(body["error"]["code"], "draining")
        self.assertTrue(body["error"]["retryable"])
        self.assertEqual(self.env.sched.store.q("SELECT COUNT(*) AS n FROM jobs")[0]["n"], 0, "被拒的提交不能入库")

    def test_drain_is_atomic_with_submit(self):
        # set_drain 返回之后，任何提交都进不了库（提交的查 drain + 入库和 set_drain 用同一把锁）
        stop = threading.Event()
        results = []

        def hammer(n):
            i = 0
            while not stop.is_set():
                i += 1
                jid = "h%d-%d" % (n, i)
                status, _ = self.env.client.call("POST", "/v1/jobs", sf.request(jid))
                results.append((time.time(), jid, status))

        threads = [threading.Thread(target=hammer, args=(n,)) for n in range(3)]
        for t in threads:
            t.start()
        time.sleep(0.2)
        st = self.env.admin.drain()
        at_drain = {r["id"] for r in self.env.sched.store.q("SELECT id FROM jobs")}
        time.sleep(0.3)
        stop.set()
        for t in threads:
            t.join(5)
        self.assertTrue(st["draining"])
        self.assertTrue(at_drain, "drain 之前应该已经收进一些任务")
        created = {r["id"] for r in self.env.sched.store.q("SELECT id FROM jobs")}
        self.assertEqual(created, at_drain, "drain 打开（接口返回）之后不能再有任务入库")
        accepted = {jid for _, jid, status in results if status == 202}
        self.assertEqual(created, accepted)
        self.assertTrue(any(status == 503 for _, _, status in results))

    def test_capabilities_while_draining(self):
        self.env.admin.drain()
        caps = self.env.client.capabilities()
        self.assertEqual(SCHEMA.validate(caps, "Capabilities"), [])
        self.assertFalse(caps["accepting"])
        self.assertIn("draining", caps["health_reasons"])
        self.env.admin.undrain()
        caps = self.env.client.capabilities()
        self.assertTrue(caps["accepting"])
        self.assertNotIn("draining", caps["health_reasons"])


class NoDispatch(DrainBase):
    env_kw = {"paused": True}

    def test_queued_jobs_are_not_dispatched_until_undrain(self):
        self.submit(sf.request("q-1", name="Q1 (2020)"))
        self.submit(sf.request("q-2", name="Q2 (2020)"))
        st = self.env.admin.drain("test")
        self.env.sched.cfg["paused"] = False          # 只剩 drain 挡着
        self.env.sched.kick.set()
        time.sleep(0.6)                               # 十几轮调度
        for jid in ("q-1", "q-2"):
            self.assertEqual(self.env.client.get(jid)["state"], "queued")
        self.assertEqual(self.fake_submits(), 0, "drain 时一个都不能派")
        st = self.status()
        self.assertEqual((st["queued"], st["running"], st["idle"], st["drained"]), (2, 0, True, True))
        self.env.admin.undrain()
        for jid in ("q-1", "q-2"):
            self.assertEqual(self.env.wait(jid, lambda j: j["state"] in TERMINAL)["state"], "succeeded")


class RunningUnaffected(DrainBase):
    env_kw = {"run_s": 1.0}

    def test_running_job_finishes_and_then_idle(self):
        self.submit(sf.request("r-1"))
        self.env.wait("r-1", lambda j: j["state"] in ("running", "verifying"))
        st = self.env.admin.drain()
        self.assertEqual((st["idle"], st["drained"], st["running"]), (False, False, 1))
        self.assertEqual([j["id"] for j in st["active_jobs"]], ["r-1"])
        job = self.env.wait("r-1", lambda j: j["state"] in TERMINAL)
        self.assertEqual(job["state"], "succeeded", "drain 不打断正在跑的任务")
        st = self.status()
        self.assertEqual((st["idle"], st["drained"], st["running"]), (True, True, 0))

    def test_retryable_failure_during_drain_requeues_without_redispatch(self):
        for f in self.env.fakes.values():
            f.fail_next = ("ffmpeg_failed", True)
        self.submit(sf.request("f-1"))
        self.env.wait("f-1", lambda j: j["state"] in ("running", "verifying"))
        self.env.admin.drain()
        self.env.wait("f-1", lambda j: j["state"] == "queued" and j["error"] is not None)
        time.sleep(0.5)
        self.assertEqual(self.env.client.get("f-1")["state"], "queued")
        self.assertEqual(self.fake_submits(), 1, "失败重排后不能再派")
        self.assertTrue(self.status()["drained"])


class Persists(DrainBase):
    env_kw = {"paused": True}

    def test_drain_survives_restart(self):
        self.submit(sf.request("p-1"))
        st = self.env.admin.drain("M-724 批 D")
        self.env.stop_scheduler()
        self.env.cfg["paused"] = False
        self.env.start()                             # 同一个库，新进程
        after = self.status()
        self.assertTrue(after["draining"])
        self.assertEqual((after["since"], after["reason"]), (st["since"], "M-724 批 D"))
        status, body = self.env.client.call("POST", "/v1/jobs", sf.request("p-2"))
        self.assertEqual((status, body["error"]["code"]), (503, "draining"))
        time.sleep(0.5)
        self.assertEqual(self.env.client.get("p-1")["state"], "queued")
        self.assertEqual(self.fake_submits(), 0)
        self.env.admin.undrain()
        self.env.stop_scheduler()
        self.env.start()
        self.assertFalse(self.status()["draining"], "关闭也要持久化")
        self.assertEqual(self.env.wait("p-1", lambda j: j["state"] in TERMINAL)["state"], "succeeded")


class InFlight(DrainBase):
    env_kw = {"n_workers": 1, "fake_cls": BlockingFake, "http_timeout_s": 8.0}

    def test_dispatch_in_progress_is_not_idle(self):
        fake = self.env.fakes["phone-a"]
        fake.gate = threading.Event()
        self.submit(sf.request("i-1"))
        self.assertTrue(fake.entered.wait(5), "调度服务没有开始派")
        st = self.env.admin.drain()
        self.assertEqual((st["dispatching"], st["running"], st["idle"]), (1, 0, False))
        fake.gate.set()
        # 打开 drain 之前已经开始的那一次派发照常完成，变成 running（仍不空闲），跑完才空闲
        self.env.wait("i-1", lambda j: j["state"] in ("running", "verifying", "succeeded"))
        _wait(lambda: self.status()["dispatching"] == 0, what="派发结束")
        self.env.wait("i-1", lambda j: j["state"] in TERMINAL)
        st = _wait(lambda: (lambda s: s if s["idle"] else None)(self.status()), what="空闲")
        self.assertTrue(st["drained"])


class IdleRules(DrainBase):
    def setUp(self):
        super().setUp()
        # 停掉调度循环，免得它把待取消的旧任务清掉
        self.env.sched.stop_event.set()
        self.env.sched.kick.set()
        time.sleep(0.15)

    def test_orphans_on_path_workers_block_idle_http_ones_do_not(self):
        sched = self.env.sched
        sched.workers["phone-b"].storage = "http"
        sched.store.x("INSERT INTO orphans VALUES (?,?)", ("phone-b", "old.d1"))
        st = sched.drain_status()
        self.assertEqual((st["orphans"], st["blocking_orphans"], st["idle"]), (1, 0, True))
        sched.store.x("INSERT INTO orphans VALUES (?,?)", ("phone-a", "old.d2"))
        st = sched.drain_status()
        self.assertEqual((st["orphans"], st["blocking_orphans"], st["idle"]), (2, 1, False))

    def test_uploads_in_progress_block_idle(self):
        sched = self.env.sched
        sched.files_srv = types.SimpleNamespace(active_uploads=lambda: 2)
        try:
            st = sched.drain_status()
            self.assertEqual((st["uploads_in_progress"], st["idle"]), (2, False))
        finally:
            sched.files_srv = None
        self.assertTrue(sched.drain_status()["idle"])

    def test_drain_on_is_idempotent(self):
        sched = self.env.sched
        a = sched.set_drain(True, "first")
        time.sleep(1.1)
        b = sched.set_drain(True, "second")
        self.assertEqual((b["since"], b["reason"]), (a["since"], "first"))
        self.assertFalse(sched.set_drain(False)["draining"])
        self.assertFalse(sched.set_drain(False)["draining"])


class AdminAuth(unittest.TestCase):
    def test_admin_api_off_without_admin_token(self):
        env = sf.Env(admin=False)
        try:
            for token in (sf.CALLER_TOKEN, sf.ADMIN_TOKEN):
                status, body = tow_api.Client(env.base_url, token).call("POST", "/v1/admin/drain", {})
                if token == sf.CALLER_TOKEN:
                    self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
                else:
                    self.assertEqual((status, body["error"]["code"]), (401, "unauthorized"))
            self.assertIsNone(env.sched.drain)
        finally:
            env.cleanup()

    def test_admin_token_must_differ_from_caller_token(self):
        env = sf.Env()
        try:
            with self.assertRaises(ValueError):
                tow_api.ApiServer(("127.0.0.1", 0), env.sched, ["same"], SCHEMA, ["same"])
            with self.assertRaises(ValueError):   # 后端没实现管理接口就不能开
                tow_api.ApiServer(("127.0.0.1", 0), fake_backend.FakeBackend(), ["a"], SCHEMA, ["b"])
        finally:
            env.cleanup()

    def test_admin_token_read_from_env(self):
        os.environ["TOW_TEST_ADMIN_TOKEN"] = " from-env \n"
        self.addCleanup(os.environ.pop, "TOW_TEST_ADMIN_TOKEN", None)
        self.assertEqual(tow_api.read_optional_token(None, "TOW_TEST_ADMIN_TOKEN"), "from-env")
        self.assertIsNone(tow_api.read_optional_token(None, "TOW_TEST_NO_SUCH_TOKEN"))
        self.assertIsNone(tow_api.read_optional_token("/nonexistent/tow-admin-token", None))
        env = sf.Env()
        try:
            env.stop_scheduler()
            env.cfg["admin_token_env"] = "TOW_TEST_ADMIN_TOKEN"
            env.sched, env.srv = tow_scheduler.start(env.cfg, tokens=[sf.CALLER_TOKEN])
            base = "http://127.0.0.1:%d" % env.srv.server_address[1]
            st = tow_api.Client(base, "from-env").drain("env")
            self.assertTrue(st["draining"])
        finally:
            env.cleanup()

    def test_bad_drain_body_rejected(self):
        env = sf.Env()
        try:
            for body in ({"reason": "x", "paused": True}, {"reason": 5}, ["x"]):
                status, data = env.admin.call("POST", "/v1/admin/drain", body)
                self.assertEqual((status, data["error"]["code"]), (400, "bad_request"), body)
            status, data = env.admin.call("PUT", "/v1/admin/drain", {})
            self.assertEqual(status, 405)
            status, data = env.admin.call("GET", "/v1/admin/other")
            self.assertEqual(status, 404)
            self.assertIsNone(env.sched.drain)
        finally:
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
