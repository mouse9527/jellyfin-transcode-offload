"""调度服务 drain（暂停接单，M-747）：拒绝新提交、不派单、跑着的不受影响、重启后保持、空闲判断、管理令牌。"""

import copy
import json
import os
import sqlite3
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
DEAD_URL = "http://127.0.0.1:9"          # discard 端口，本机没人听：连接被拒（OSError）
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
        self.results = []          # (worker 任务 id, 状态码)：卡住的提交最后怎么处理的

    def submit(self, request):
        if self.gate is not None:
            self.entered.set()
            self.gate.wait(10)
        try:
            out = super().submit(request)
        except tow_api.ApiError as e:
            self.results.append((request["id"], e.status))
            raise
        self.results.append((request["id"], out[0]))
        return out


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

    def test_any_orphan_blocks_idle_whatever_the_storage(self):
        # http 方式的手机也算：授权失效只说明它写不进 NAS，不说明它已经停了；要 worker 确认终态或 404 才放行
        sched = self.env.sched
        sched.workers["phone-b"].storage = "http"
        sched.store.x("INSERT INTO orphans VALUES (?,?)", ("phone-b", "old.d1"))
        st = sched.drain_status()
        self.assertEqual((st["orphans"], st["idle"]), (1, False))
        sched.store.x("INSERT INTO orphans VALUES (?,?)", ("phone-a", "old.d2"))
        self.assertEqual(sched.drain_status()["orphans"], 2)
        # 两台手机上都没有这两个任务（404）→ 确认后移除
        sched.cancel_orphans()
        st = sched.drain_status()
        self.assertEqual((st["orphans"], st["idle"]), (0, True))

    def test_leftover_pending_dispatch_blocks_idle_until_checked(self):
        # 重启前留下的派发记录：核对之前算 dispatching、不空闲；worker 上没有（404）→ 删记录、收回授权
        sched = self.env.sched
        now = tow_api.utc_now()
        sched.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, dispatches) VALUES (?,?,?,?,?,?)",
                      ("lp-1", json.dumps(sf.request("lp-1")), "queued", now, now, 1))
        sched.store.x("INSERT INTO pending_dispatches VALUES (?,?,?,?,?)", ("lp-1.d1", "lp-1", "phone-a", 1, time.time()))
        sched.store.x("INSERT INTO grants (token, job_id, worker_job_id, dispatch_n, source_path, out_dir, basename, created) "
                      "VALUES ('t' || hex(randomblob(8)), 'lp-1', 'lp-1.d1', 1, '/s', '/o', 'b', ?)", (time.time(),))
        token = sched.store.q("SELECT token FROM grants")[0]["token"]
        sched.set_drain(True, "test")
        st = sched.drain_status()
        self.assertEqual((st["dispatching"], st["idle"], st["drained"]), (1, False, False))
        self.assertIsNotNone(sched.grant_lookup(token), "核对前授权还在（可能被接管）")
        sched.revoke_grants(time.time())
        self.assertIsNotNone(sched.grant_lookup(token), "收回授权要等核对完")
        sched.reconcile_pending(time.time())
        st = sched.drain_status()
        self.assertEqual((st["dispatching"], st["orphans"], st["drained"]), (0, 0, True))
        self.assertIsNone(sched.grant_lookup(token))
        # 确认用的是 DELETE（封住 id），不是 GET：还在路上的旧提交之后到也入不了队
        self.assertIn("lp-1.d1", self.env.fakes["phone-a"].fenced)
        late = sf.request("lp-1")
        late["id"] = "lp-1.d1"
        with self.assertRaises(tow_api.ApiError) as cm:
            self.env.fakes["phone-a"].submit(late)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(sched.get_job("lp-1")["state"], "queued")

    def test_leftover_pending_on_unreachable_worker_becomes_orphan(self):
        sched = self.env.sched
        now = tow_api.utc_now()
        sched.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, dispatches) VALUES (?,?,?,?,?,?)",
                      ("lu-1", json.dumps(sf.request("lu-1")), "queued", now, now, 1))
        sched.store.x("INSERT INTO pending_dispatches VALUES (?,?,?,?,?)", ("lu-1.d1", "lu-1", "phone-a", 1, time.time()))
        good = sched.workers["phone-a"].client.base
        sched.workers["phone-a"].client.base = DEAD_URL
        sched.reconcile_pending(time.time())
        st = sched.drain_status()
        self.assertEqual((st["dispatching"], st["orphans"], st["idle"]), (0, 1, False), "问不到就记成待取消，不放行")
        sched.cancel_orphans()
        self.assertFalse(sched.drain_status()["idle"], "手机还连不上")
        sched.workers["phone-a"].client.base = good
        sched.cancel_orphans()
        self.assertTrue(sched.drain_status()["idle"], "手机回来、确认没有这个任务后放行")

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


class RestartMidDispatch(DrainBase):
    """手机已经接单、调度服务还没记下 running 就重启（审查意见 1）。"""
    env_kw = {"n_workers": 1, "fake_cls": BlockingFake, "http_timeout_s": 8.0, "run_s": 1.5}

    def test_dispatch_accepted_before_crash_is_adopted_not_reported_idle(self):
        fake = self.env.fakes["phone-a"]
        fake.gate = threading.Event()
        self.submit(sf.request("cr-1"))
        self.assertTrue(fake.entered.wait(5))
        self.assertEqual(self.env.admin.drain("test")["dispatching"], 1)
        # 模拟进程在派发途中退出：停掉服务、关掉旧库连接，旧的派发线程之后写不进库
        old = self.env.sched
        self.env.stop_scheduler()
        old.store.db.close()
        fake.gate.set()
        _wait(lambda: "cr-1.d1" in fake.jobs, what="手机收下任务")
        self.env.start()
        seen = []
        deadline = time.time() + 15
        while time.time() < deadline:
            st = self.status()
            job = self.env.client.get("cr-1")
            seen.append((st["drained"], job["state"]))
            if job["state"] in TERMINAL:
                break
            self.assertFalse(st["drained"], "手机还在跑重启前派出的任务，不能报空闲：%s" % st)
            time.sleep(0.05)
        self.assertEqual(self.env.client.get("cr-1")["state"], "succeeded", seen)
        job = self.env.client.get("cr-1")
        self.assertEqual(job["assigned_to"], "phone-a")
        self.assertEqual(len(fake.submits), 1, "接管，不重派")
        st = _wait(lambda: (lambda x: x if x["drained"] else None)(self.status()), what="空闲")
        self.assertEqual((st["dispatching"], st["running"], st["orphans"]), (0, 0, 0))


class LateSubmit(DrainBase):
    """派发结果不明（超时），worker 回 404 之后原提交才到（复审意见 1）：放行之后原提交不能再入队。"""
    env_kw = {"n_workers": 1, "fake_cls": BlockingFake, "http_timeout_s": 0.5}

    def test_submit_arriving_after_confirmed_404_cannot_enqueue(self):
        fake = self.env.fakes["phone-a"]
        fake.gate = threading.Event()
        self.submit(sf.request("ls-1"))
        self.assertTrue(fake.entered.wait(5))
        self.env.admin.drain()
        # 调度这边 0.5 秒超时 → 结果不明 → 待取消 → DELETE 回 404 fenced（worker 封住这个 id）→ 放行
        _wait(lambda: (lambda x: x if x["drained"] else None)(self.status()), what="空闲")
        self.assertIn("ls-1.d1", fake.fenced)
        fake.gate.set()                               # 卡在 worker 里的原提交这时才处理
        _wait(lambda: fake.results, what="原提交处理完")
        self.assertEqual(fake.results, [("ls-1.d1", 409)])
        self.assertNotIn("ls-1.d1", fake.jobs, "放行之后原提交不能入队")
        self.assertTrue(self.status()["drained"])
        self.assertEqual(self.env.client.get("ls-1")["state"], "queued")


class RecordFailure(DrainBase):
    """手机已接单（202），但调度写 running 失败（复审意见 2）：待确认记录不能丢，核对接管前不报空闲。"""
    env_kw = {"n_workers": 1, "fake_cls": BlockingFake, "http_timeout_s": 8.0, "run_s": 1.5}

    def test_unrecorded_dispatch_keeps_pending_and_is_adopted(self):
        sched = self.env.sched
        fake = self.env.fakes["phone-a"]
        fake.gate = threading.Event()
        store = sched.store
        orig = store.x
        failed = []

        def flaky(sql, args=()):
            if not failed and sql.startswith("UPDATE jobs SET state='running'") and "progress=?" in sql:
                failed.append(sql)
                raise sqlite3.OperationalError("database is locked")
            return orig(sql, args)

        store.x = flaky
        self.submit(sf.request("rf-1"))
        self.assertTrue(fake.entered.wait(5))
        self.env.admin.drain()
        fake.gate.set()
        _wait(lambda: failed, what="记账失败")
        seen = []
        deadline = time.time() + 15
        while time.time() < deadline:
            st = self.status()
            job = self.env.client.get("rf-1")
            seen.append((st["drained"], st["dispatching"], job["state"]))
            if job["state"] in TERMINAL:
                break
            self.assertFalse(st["drained"], "手机在跑没记上账的任务，不能报空闲：%s" % st)
            time.sleep(0.05)
        job = self.env.client.get("rf-1")
        self.assertEqual((job["state"], job["assigned_to"]), ("succeeded", "phone-a"), seen)
        self.assertEqual(len(fake.submits), 1, "接管，不重派")
        st = _wait(lambda: (lambda x: x if x["drained"] else None)(self.status()), what="空闲")
        self.assertEqual((st["dispatching"], st["running"], st["orphans"]), (0, 0, 0))


class StubbornFake(fake_backend.FakeBackend):
    """取消请求返回时任务还没停（真 worker 最多等 30 秒就返回），要 release 之后才真正停下。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stubborn = False
        self.pending_cancel = set()

    def cancel_job(self, job_id):
        if not self.stubborn:
            return super().cancel_job(job_id)
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None:
                self.cancels.append(job_id)
                self.pending_cancel.add(job_id)
                self._advance(job)
                return copy.deepcopy(job)
        return super().cancel_job(job_id)          # 没有这个任务：照常封号、回 404 fenced

    def release(self):
        self.stubborn = False
        for jid in list(self.pending_cancel):
            super().cancel_job(jid)
        self.pending_cancel.clear()


class NotYetStopped(DrainBase):
    """取消还没完成、手机失联（审查意见 2）：确认终态或确认手机上没有这个任务之前都不算空闲。"""
    env_kw = {"n_workers": 1, "fake_cls": StubbornFake, "orphan_recancel_s": 0.5}

    def test_cancel_not_finished_keeps_not_idle(self):
        fake = self.env.fakes["phone-a"]
        fake.stubborn = True
        self.submit(sf.request("nc-1", slow=True))
        self.env.wait("nc-1", lambda j: j["state"] == "running")
        self.env.admin.drain()
        self.assertEqual(self.env.client.cancel("nc-1")["state"], "cancelled")
        st = self.status()
        self.assertEqual((st["running"], st["orphans"], st["idle"]), (0, 1, False), "手机上还在跑")
        time.sleep(1.2)                                # 期间核对、再发取消，手机都还没停
        self.assertFalse(self.status()["idle"])
        self.assertNotIn(fake.jobs["nc-1.d1"]["state"], TERMINAL)
        fake.release()
        st = _wait(lambda: (lambda x: x if x["drained"] else None)(self.status()), what="空闲")
        self.assertEqual(st["orphans"], 0)

    def test_lost_worker_keeps_not_idle_until_it_confirms(self):
        sched = self.env.sched
        fake = self.env.fakes["phone-a"]
        self.submit(sf.request("lw-1", slow=True))
        self.env.wait("lw-1", lambda j: j["state"] == "running")
        self.env.admin.drain()
        good = sched.workers["phone-a"].client.base
        sched.workers["phone-a"].client.base = DEAD_URL          # 手机失联（lost_after_s = 1s）
        self.env.wait("lw-1", lambda j: j["state"] == "queued", timeout=10)
        st = self.status()
        self.assertEqual((st["running"], st["orphans"], st["idle"]), (0, 1, False), "失联换机后手机可能还在转")
        time.sleep(0.6)
        self.assertFalse(self.status()["idle"])
        self.assertNotIn(fake.jobs["lw-1.d1"]["state"], TERMINAL)
        sched.workers["phone-a"].client.base = good              # 手机回来：取消并确认停下
        st = _wait(lambda: (lambda x: x if x["drained"] else None)(self.status()), what="空闲")
        self.assertEqual(fake.jobs["lw-1.d1"]["state"], "cancelled")
        self.assertEqual(self.env.client.get("lw-1")["state"], "queued", "drain 时不重派")
        self.assertEqual(len(fake.submits), 1)


class LegacyFake(BlockingFake):
    """还不会封号的旧版 worker：DELETE 没有的 id 只回普通 404 not_found，之后同 id 的提交照样入队。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.legacy = True

    def cancel_job(self, job_id):
        with self.lock:
            unknown = job_id not in self.jobs
        if self.legacy and unknown:
            raise tow_api.ApiError(404, "not_found", "没有这个任务")
        return super().cancel_job(job_id)


class LegacyWorker(DrainBase):
    """混跑或回滚到旧版 worker（复审第 3 轮）：普通 404 不是封号确认，调度不能据此报空闲。"""
    env_kw = {"n_workers": 1, "fake_cls": LegacyFake, "http_timeout_s": 0.5}

    def test_plain_404_from_old_worker_keeps_not_drained(self):
        fake = self.env.fakes["phone-a"]
        fake.gate = threading.Event()
        self.submit(sf.request("lg-1"))
        self.assertTrue(fake.entered.wait(5))
        self.env.admin.drain()
        # 调度 0.5 秒超时 → 结果不明 → 待取消；旧 worker 对 DELETE 只回普通 404、不封号 → 不放行
        _wait(lambda: self.status()["orphans"] == 1, what="记成待取消")
        deadline = time.time() + 1.5
        while time.time() < deadline:
            st = self.status()
            self.assertFalse(st["drained"], "旧 worker 没确认封号，不能报空闲：%s" % st)
            self.assertEqual(st["orphans"], 1)
            time.sleep(0.05)
        self.assertNotIn("lg-1.d1", fake.fenced)
        fake.gate.set()                               # 原提交这时才处理：旧 worker 照样入队
        _wait(lambda: fake.results, what="原提交处理完")
        self.assertEqual(fake.results, [("lg-1.d1", 202)])
        # 调度随后在 worker 上看到它、叫它取消，确认到终态之后才放行
        st = _wait(lambda: (lambda x: x if x["drained"] else None)(self.status()), what="空闲")
        self.assertIn(fake.jobs["lg-1.d1"]["state"], TERMINAL)
        self.assertEqual(st["orphans"], 0)
        self.assertEqual(self.env.client.get("lg-1")["state"], "queued", "drain 时不重派")
        self.assertEqual(len(fake.submits), 1)

    def test_leftover_pending_on_old_worker_stays_not_idle_until_fenced(self):
        sched = self.env.sched
        fake = self.env.fakes["phone-a"]
        sched.stop_event.set()                        # 停掉调度循环，逐步手动推进
        sched.kick.set()
        time.sleep(0.15)
        now = tow_api.utc_now()
        sched.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, dispatches) VALUES (?,?,?,?,?,?)",
                      ("lo-1", json.dumps(sf.request("lo-1")), "queued", now, now, 1))
        sched.store.x("INSERT INTO pending_dispatches VALUES (?,?,?,?,?)", ("lo-1.d1", "lo-1", "phone-a", 1, time.time()))
        sched.set_drain(True, "test")
        sched.reconcile_pending(time.time())
        st = sched.drain_status()
        self.assertEqual((st["dispatching"], st["orphans"], st["drained"]), (0, 1, False), "普通 404 不算确认，记成待取消")
        for _ in range(3):
            sched.cancel_orphans()
            self.assertFalse(sched.drain_status()["drained"], "旧 worker 一直只回普通 404：一直不放行")
        self.assertNotIn("lo-1.d1", fake.fenced)
        fake.legacy = False                           # worker 升级到会封号的版本
        sched.cancel_orphans()
        st = sched.drain_status()
        self.assertEqual((st["orphans"], st["drained"]), (0, True))
        self.assertIn("lo-1.d1", fake.fenced)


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
