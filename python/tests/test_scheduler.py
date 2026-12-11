"""调度服务：路径映射、每台并发 1、换机重试、计次规则、离线降级、失联、持久化、暂停、优先级。"""

import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest

import fake_backend
import scheduler_fixture as sf
import tow_scheduler

TERMINAL = ("succeeded", "failed", "cancelled")


class Pure(unittest.TestCase):
    def test_map_path(self):
        pm = [{"caller": "/media/videostation", "worker": "/mnt/nas/VideoStation"},
              {"caller": "/media/videostation/TV", "worker": "/mnt/tv"}]
        self.assertEqual(tow_scheduler.map_path("/media/videostation/Movie/a.mkv", pm, "to_worker"), "/mnt/nas/VideoStation/Movie/a.mkv")
        self.assertEqual(tow_scheduler.map_path("/media/videostation/TV/s/e.mkv", pm, "to_worker"), "/mnt/tv/s/e.mkv")
        self.assertEqual(tow_scheduler.map_path("/mnt/tv/s/e.mp4", pm, "to_caller"), "/media/videostation/TV/s/e.mp4")
        self.assertIsNone(tow_scheduler.map_path("/media/videostationX/a", pm, "to_worker"))
        self.assertIsNone(tow_scheduler.map_path("/other/a", pm, "to_worker"))
        self.assertIsNone(tow_scheduler.map_path("/media/videostation/../../etc/passwd", pm, "to_worker"))

    def test_windows(self):
        t = lambda h, m: time.struct_time((2026, 12, 10, h, m, 0, 3, 344, 0))
        self.assertTrue(tow_scheduler.in_windows([], t(12, 0)))
        self.assertTrue(tow_scheduler.in_windows(["00:00-08:00"], t(7, 59)))
        self.assertFalse(tow_scheduler.in_windows(["00:00-08:00"], t(8, 0)))
        self.assertTrue(tow_scheduler.in_windows(["22:00-06:00"], t(23, 30)))
        self.assertTrue(tow_scheduler.in_windows(["22:00-06:00"], t(5, 0)))
        self.assertFalse(tow_scheduler.in_windows(["22:00-06:00"], t(12, 0)))

    def test_worker_job_id(self):
        self.assertEqual(tow_scheduler.worker_job_id("abc", 2), "abc.d2")
        long_id = "a" * 128
        wid = tow_scheduler.worker_job_id(long_id, 3)
        self.assertLessEqual(len(wid), 128)
        self.assertTrue(wid.endswith(".d3"))

    def test_failure_decision(self):
        fd = tow_scheduler.failure_decision
        self.assertEqual(fd({"code": "ffmpeg_failed", "retryable": True}, 0, 3), ("retry", 1))
        self.assertEqual(fd({"code": "ffmpeg_failed", "retryable": True}, 2, 3), ("fail", 3))
        self.assertEqual(fd({"code": "thermal", "retryable": True}, 2, 3), ("retry", 2))
        self.assertEqual(fd({"code": "unsupported_source", "retryable": False}, 0, 3), ("fail", 0))

    def test_pick_worker(self):
        caps = {"a": sf.fake_backend.default_caps(), "b": sf.fake_backend.default_caps()}
        target = sf.request("x")["target"]
        self.assertEqual(tow_scheduler.pick_worker(target, ["a", "b"], caps, []), "a")
        self.assertEqual(tow_scheduler.pick_worker(target, ["a", "b"], caps, ["a"]), "b")
        self.assertEqual(tow_scheduler.pick_worker(target, ["a"], caps, ["a"]), "a")   # 单台降级
        self.assertIsNone(tow_scheduler.pick_worker(target, ["c"], caps, []))           # 不知道能力的不派


class Behaviour(unittest.TestCase):
    cfg_over = {}

    def setUp(self):
        self.env = sf.Env(**self.cfg_over)
        self.a = self.env.fakes["phone-a"]
        self.b = self.env.fakes["phone-b"]

    def tearDown(self):
        self.env.cleanup()

    def submit(self, req):
        status, job = self.env.client.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, job)
        return job

    def done(self, job_id, timeout=15.0):
        return self.env.wait(job_id, lambda j: j["state"] in TERMINAL, timeout)

    def test_path_mapping_both_ways(self):
        self.submit(sf.request("pm-1"))
        job = self.done("pm-1")
        self.assertEqual(job["state"], "succeeded", job)
        sent = (self.a.submits + self.b.submits)[0]
        self.assertEqual(sent["source"]["path"], "/mnt/nas/VideoStation/Movie/A (2020)/A (2020).mkv")
        self.assertEqual(sent["id"], "pm-1.d1")
        self.assertEqual(job["result"]["path"], "/media/videostation/Movie/A (2020)/A (2020) - 2160p HEVC HDR10.mp4")
        self.assertIn(job["assigned_to"], ("phone-a", "phone-b"))

    def test_one_job_per_phone(self):
        for i in range(3):
            self.submit(sf.request("c-%d" % i, name="C%d" % i, slow=True))
        self.env.wait("c-0", lambda j: j["state"] == "running")
        self.env.wait("c-1", lambda j: j["state"] == "running")
        time.sleep(0.5)
        jobs = [self.env.client.get("c-%d" % i) for i in range(3)]
        running = [j for j in jobs if j["state"] == "running"]
        self.assertEqual(len(running), 2, jobs)
        self.assertEqual({j["assigned_to"] for j in running}, {"phone-a", "phone-b"})
        self.assertEqual(jobs[2]["state"], "queued")
        caps = self.env.client.capabilities()
        self.assertEqual((caps["running"], caps["queued"], caps["max_concurrency"]), (2, 1, 2))
        for i in range(3):
            self.env.client.cancel("c-%d" % i)

    def test_failover_to_other_phone(self):
        self.a.fail_next = ("ffmpeg_failed", True)
        self.b.accepting = False
        self.submit(sf.request("f-1"))
        deadline = time.time() + 10
        while not self.a.submits and time.time() < deadline:
            time.sleep(0.02)
        self.b.accepting = True
        job = self.done("f-1")
        self.assertEqual(job["state"], "succeeded", job)
        self.assertEqual(job["assigned_to"], "phone-b")
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(self.b.submits[0]["id"], "f-1.d2")

    def test_non_retryable_fails_at_once(self):
        self.a.fail_next = ("unsupported_source", False)
        self.b.fail_next = ("unsupported_source", False)
        self.submit(sf.request("nr-1"))
        job = self.done("nr-1")
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["error"]["code"], "unsupported_source")
        self.assertEqual(job["attempts"], 1)

    def test_single_phone_offline(self):
        self.a.healthy = False
        for i in range(2):
            self.submit(sf.request("o-%d" % i, name="O%d" % i))
        for i in range(2):
            job = self.done("o-%d" % i)
            self.assertEqual(job["state"], "succeeded")
            self.assertEqual(job["assigned_to"], "phone-b")
        self.assertEqual(self.a.submits, [])

    def test_both_offline_waits(self):
        self.a.healthy = False
        self.b.healthy = False
        self.submit(sf.request("w-1"))
        time.sleep(0.6)
        self.assertEqual(self.env.client.get("w-1")["state"], "queued")
        caps = self.env.client.capabilities()
        self.assertFalse(caps["healthy"])
        self.assertIn("no_healthy_worker", caps["health_reasons"])
        self.assertTrue(caps["video"], "离线时仍用上次记下的能力")
        self.b.healthy = True
        self.assertEqual(self.done("w-1")["state"], "succeeded")

    def test_lost_worker_requeues(self):
        self.b.accepting = False
        self.submit(sf.request("l-1", slow=True))
        self.env.wait("l-1", lambda j: j["state"] == "running" and j["assigned_to"] == "phone-a")
        self.env.stop_fake("phone-a")
        self.b.accepting = True
        job = self.env.wait("l-1", lambda j: j["assigned_to"] == "phone-b" and j["state"] == "running", timeout=10)
        self.assertEqual(job["error"]["code"], "worker_lost")
        rows = self.env.sched.store.q("SELECT * FROM orphans")
        self.assertEqual([(r["worker"], r["worker_job_id"]) for r in rows], [("phone-a", "l-1.d1")])
        self.env.client.cancel("l-1")

    def test_job_vanished_on_worker(self):
        self.b.accepting = False
        self.submit(sf.request("v-1", slow=True))
        self.env.wait("v-1", lambda j: j["state"] == "running" and j["assigned_to"] == "phone-a")
        with self.a.lock:
            self.a.jobs.clear()
        self.b.accepting = True
        job = self.env.wait("v-1", lambda j: j["assigned_to"] == "phone-b", timeout=10)
        self.assertEqual(job["error"]["code"], "worker_lost")
        self.env.client.cancel("v-1")

    def test_cancel_reaches_worker(self):
        self.submit(sf.request("x-1", slow=True))
        job = self.env.wait("x-1", lambda j: j["state"] == "running")
        out = self.env.client.cancel("x-1")
        self.assertEqual(out["state"], "cancelled")
        fake = self.env.fakes[job["assigned_to"]]
        self.assertEqual(fake.cancels, ["x-1.d1"])
        self.assertEqual(fake.jobs["x-1.d1"]["state"], "cancelled")

    def test_path_not_mapped(self):
        req = sf.request("nm-1")
        req["source"]["path"] = "/srv/other/a.mkv"
        status, body = self.env.client.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "path_not_mapped")

    def test_restart_keeps_state_and_caps(self):
        self.submit(sf.request("r-1"))
        self.assertEqual(self.done("r-1")["state"], "succeeded")
        self.env.stop_scheduler()
        for name in list(self.env.fake_srv):
            self.env.stop_fake(name)
        self.env.start()
        job = self.env.client.get("r-1")
        self.assertEqual(job["state"], "succeeded")
        caps = self.env.client.capabilities()
        self.assertFalse(caps["healthy"])
        self.assertTrue(caps["video"])
        self.assertEqual(self.env.client.call("POST", "/v1/jobs", sf.request("r-1"))[0], 200)

    def test_priority_order(self):
        self.a.healthy = False
        self.submit(sf.request("p-0", name="P0", slow=True))
        self.env.wait("p-0", lambda j: j["state"] == "running")
        self.submit(sf.request("p-low", name="PL", priority=-5))
        self.submit(sf.request("p-high", name="PH", priority=10))
        time.sleep(0.2)
        self.env.client.cancel("p-0")
        self.assertEqual(self.done("p-low")["state"], "succeeded")
        # phone-a 刚标成不健康时，调度服务可能还没刷新健康状态、先派给它被 503 拒了（派发编号会加 1），所以只比任务 id 的顺序
        self.assertEqual([r["id"].rsplit(".d", 1)[0] for r in self.b.submits], ["p-0", "p-high", "p-low"])


class Exhausted(unittest.TestCase):
    def setUp(self):
        self.env = sf.Env(max_attempts=2)

    def tearDown(self):
        self.env.cleanup()

    def test_gives_up_after_max_attempts(self):
        self.env.fakes["phone-a"].fail_next = ("ffmpeg_failed", True)
        self.env.fakes["phone-b"].fail_next = ("ffmpeg_failed", True)
        self.env.client.submit(sf.request("e-1"))
        job = self.env.wait("e-1", lambda j: j["state"] in TERMINAL)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["error"]["code"], "ffmpeg_failed")
        self.assertFalse(job["error"]["retryable"])
        self.assertIn("已重试 2 次", job["error"]["message"])
        self.assertEqual(job["attempts"], 2)

    def test_thermal_does_not_count(self):
        self.env.fakes["phone-a"].fail_next = ("thermal", True)
        self.env.fakes["phone-b"].fail_next = ("thermal", True)
        self.env.client.submit(sf.request("t-1"))
        job = self.env.wait("t-1", lambda j: j["state"] in TERMINAL)
        self.assertEqual(job["state"], "succeeded", job)
        self.assertEqual(job["attempts"], 3)


class _FlakyCommit:
    """包一层连接：前 fail 次 COMMIT 直接报错、不真正提交，事务留在连接上（和 SQLite 遇到 SQLITE_BUSY 时一样）。"""

    def __init__(self, db, fail=1):
        self._db = db
        self.fail = fail

    def execute(self, sql, *args):
        if sql == "COMMIT" and self.fail:
            self.fail -= 1
            raise sqlite3.OperationalError("database is locked")
        return self._db.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._db, name)


class StoreTransaction(unittest.TestCase):
    """COMMIT 失败（复审 PR #8）：回滚、放锁后连接不能还停在事务里，下一笔事务和普通写入照常。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tow-tx-")
        self.path = os.path.join(self.dir, "s.sqlite3")
        self.store = tow_scheduler.Store(self.path)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def committed(self, key):
        # 另开一条连接看：只有真正提交了的才看得到
        db = sqlite3.connect(self.path)
        try:
            return db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        finally:
            db.close()

    def test_commit_failure_rolls_back_and_next_transaction_works(self):
        real = self.store.db
        self.store.db = _FlakyCommit(real)
        with self.assertRaises(sqlite3.OperationalError):
            with self.store.transaction():
                self.store.x("INSERT INTO settings (key, value) VALUES ('a', '1')")
        self.assertFalse(real.in_transaction, "提交失败后要回滚，不能还停在事务里")
        self.assertIsNone(self.committed("a"))
        self.assertEqual(self.store.q("SELECT * FROM settings WHERE key='a'"), [])
        # 下一笔事务能开、能提交（不会报「事务已开启」）
        with self.store.transaction():
            self.store.x("INSERT INTO settings (key, value) VALUES ('b', '2')")
        self.assertEqual(tuple(self.committed("b")), ("2",))
        # 事务之外的普通写入（例如 drain 开关）是自动提交的，不会混进没提交的事务
        self.store.x("INSERT INTO settings (key, value) VALUES ('drain', '{}')")
        self.assertFalse(real.in_transaction)
        self.assertEqual(tuple(self.committed("drain")), ("{}",))

    def test_exception_inside_rolls_back(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.store.x("INSERT INTO settings (key, value) VALUES ('c', '3')")
                raise RuntimeError("boom")
        self.assertFalse(self.store.db.in_transaction)
        self.assertIsNone(self.committed("c"))


class AlwaysHotFake(fake_backend.FakeBackend):
    """名字里带 Hot 的片每次跑都因过热被 worker 停掉（thermal，可重试），其它片正常。"""

    def submit(self, request):
        out = super().submit(request)
        if out[0] == 202 and "Hot" in request["source"]["path"]:
            with self.lock:
                self.fail_plan[request["id"]] = ("thermal", True)
        return out


class ThermalLoop(unittest.TestCase):
    """单台手机、两部片（复审 PR #8）：一部总在转完前过热，不能无限重排、一直占住队首，后面的片要能派出去。"""

    def setUp(self):
        self.env = sf.Env(n_workers=1, fake_cls=AlwaysHotFake, max_thermal_stops=3)

    def tearDown(self):
        self.env.cleanup()

    def test_repeatedly_hot_job_gives_way_then_fails(self):
        fake = self.env.fakes["phone-a"]
        self.env.client.submit(sf.request("hot-1", name="Hot (2020)"))
        deadline = time.time() + 10
        while not fake.submits and time.time() < deadline:      # 先让这部片派出去、在跑
            time.sleep(0.01)
        self.env.client.submit(sf.request("cool-1", name="Cool (2021)"))     # 同优先级、提交得更晚
        cool = self.env.wait("cool-1", lambda j: j["state"] in TERMINAL)
        hot = self.env.wait("hot-1", lambda j: j["state"] in TERMINAL)
        self.assertEqual(cool["state"], "succeeded", cool)
        self.assertEqual(hot["state"], "failed", hot)
        self.assertEqual(hot["error"]["code"], "thermal")
        self.assertFalse(hot["error"]["retryable"], "到上限就不再自动重排")
        self.assertIn("已因过热停止 3 次", hot["error"]["message"])
        hot_runs = [r for r in fake.submits if "Hot" in r["source"]["path"]]
        self.assertEqual(len(hot_runs), 3)
        # 过热停过一次之后，后提交的片先派，不用等这部片耗完 3 次
        order = ["hot" if "Hot" in r["source"]["path"] else "cool" for r in fake.submits]
        self.assertEqual(order[:2], ["hot", "cool"], order)
        self.assertLessEqual(cool["finished_at"], hot["finished_at"])

    def test_count_write_failure_rolls_back_and_counts_once(self):
        # 改任务状态和写过热计数在同一个事务里（复审 PR #8）：计数写失败时任务状态一起回滚，
        # 下一轮再看到这次过热时只计一次——漏计会多派一次（4 次），重复计会少派一次（2 次）
        store = self.env.sched.store
        orig = store.x
        failed = []

        def flaky(sql, args=()):
            if not failed and sql.startswith("INSERT OR REPLACE INTO thermal_stops"):
                failed.append(sql)
                raise sqlite3.OperationalError("database is locked")
            return orig(sql, args)

        store.x = flaky
        try:
            self.env.client.submit(sf.request("hot-3", name="Hot (2023)"))
            hot = self.env.wait("hot-3", lambda j: j["state"] in TERMINAL)
        finally:
            store.x = orig
        self.assertTrue(failed, "要真的模拟到写计数失败")
        self.assertEqual((hot["state"], hot["error"]["retryable"]), ("failed", False), hot)
        self.assertIn("已因过热停止 3 次", hot["error"]["message"])
        self.assertEqual(len(self.env.fakes["phone-a"].submits), 3, "这次过热没漏计、也没重复计")
        self.assertEqual(self.env.sched._thermal_stops("hot-3"), 3)

    def test_rollback_keeps_job_on_its_dispatch(self):
        # 事务回滚后任务还是 running、还挂在原派发上（不是已经重排、计数却丢了）
        sched = self.env.sched
        sched.stop_event.set()
        sched.kick.set()
        time.sleep(0.2)
        now = tow_scheduler.tow_api.utc_now()
        sched.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, assigned_to, worker_job_id, dispatches) "
                      "VALUES (?,?,?,?,?,?,?,?)", ("rb-1", json.dumps(sf.request("rb-1")), "running", now, now, "phone-a", "rb-1.d1", 1))
        row = sched.store.q("SELECT * FROM jobs WHERE id='rb-1'")[0]
        orig = sched._record_thermal

        def boom(*_a):
            raise sqlite3.OperationalError("disk I/O error")

        sched._record_thermal = boom
        with self.assertRaises(sqlite3.OperationalError):
            sched._failed_remote(row, {"code": "thermal", "message": "hot", "retryable": True}, time.time())
        sched._record_thermal = orig
        job = sched.store.q("SELECT state, worker_job_id FROM jobs WHERE id='rb-1'")[0]
        self.assertEqual((job["state"], job["worker_job_id"]), ("running", "rb-1.d1"))
        self.assertEqual(sched._thermal_stops("rb-1"), 0)
        sched._failed_remote(row, {"code": "thermal", "message": "hot", "retryable": True}, time.time())
        job = sched.store.q("SELECT state, worker_job_id FROM jobs WHERE id='rb-1'")[0]
        self.assertEqual((job["state"], job["worker_job_id"]), ("queued", None))
        self.assertEqual(sched._thermal_stops("rb-1"), 1)
        sched._failed_remote(row, {"code": "thermal", "message": "hot", "retryable": True}, time.time())
        self.assertEqual(sched._thermal_stops("rb-1"), 1, "同一次派发的过热再报一次不重复计")

    def test_limit_zero_means_unlimited(self):
        self.env.sched.cfg["max_thermal_stops"] = 0
        self.env.client.submit(sf.request("hot-2", name="Hot (2022)"))
        fake = self.env.fakes["phone-a"]
        deadline = time.time() + 10
        while time.time() < deadline and len(fake.submits) < 5:
            time.sleep(0.05)
        self.assertGreaterEqual(len(fake.submits), 5)
        self.assertNotIn(self.env.client.get("hot-2")["state"], TERMINAL)
        self.env.client.cancel("hot-2")


class RequeueClearsProgress(unittest.TestCase):
    """中止后重新排队（M-811）：不续转，排队时不能还带着上次那一刻的进度。"""

    def setUp(self):
        # 转一次要 1.5 秒，调度服务能先读到中途的进度；退避 60 秒，让任务停在排队里
        self.env = sf.Env(n_workers=1, run_s=1.5, retry_backoff_s=60, max_thermal_stops=3)

    def tearDown(self):
        self.env.cleanup()

    def test_progress_cleared_on_requeue(self):
        self.env.fakes["phone-a"].fail_next = ("thermal", True)
        self.env.client.submit(sf.request("rq-1", name="Requeue (2020)"))
        running = self.env.wait("rq-1", lambda j: j["state"] == "running" and j["progress"]["percent"] is not None)
        self.assertGreater(running["progress"]["percent"], 0)
        job = self.env.wait("rq-1", lambda j: j["state"] == "queued" and (j["error"] or {}).get("code") == "thermal")
        self.assertEqual(job["progress"], {"percent": None, "speed": None, "out_time_s": None, "eta_s": None}, job)
        self.env.client.cancel("rq-1")


class Paused(unittest.TestCase):
    def setUp(self):
        self.env = sf.Env(paused=True)

    def tearDown(self):
        self.env.cleanup()

    def test_paused_keeps_queue(self):
        self.env.client.submit(sf.request("pa-1"))
        time.sleep(0.5)
        self.assertEqual(self.env.client.get("pa-1")["state"], "queued")
        self.assertIn("paused", self.env.client.capabilities()["health_reasons"])


if __name__ == "__main__":
    unittest.main()
