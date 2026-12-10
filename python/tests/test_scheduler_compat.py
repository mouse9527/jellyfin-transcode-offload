"""新旧调度服务共用一个库（M-747 C6 回退）：旧版 = 617364b（tests/legacy_617364b/ 里原样拷贝的代码）。

- 旧版打开新版建的、里面有挂起任务的库：能启动，jobs 能读，挂起的任务就是普通的 queued（旧版不认识 holds 表）；
- 冻结启动（paused: true）的旧版不派单，挂起的任务照样显示 queued；不冻结的旧版会把它当普通排队任务派出去
  （这是回退时要先冻结、再由人决定的原因，见 SCHEDULER.md「回退」）；
- 新版打开旧版写的库：能启动，原有任务都在，能照常派单。
旧版在子进程里跑（模块名和新版一样，不能在同一个进程里导入），用 -I 隔离，只从 legacy 目录导入。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import fake_backend
import scheduler_fixture as sf
import tow_api
import tow_scheduler

LEGACY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "legacy_617364b")

RUNNER = r"""
import json, sys, time
legacy = sys.argv[1]
sys.path.insert(0, legacy)
import tow_scheduler as ts
assert ts.__file__.startswith(legacy), ts.__file__
assert "pending_dispatches" not in ts.SCHEMA, "导入的不是 617364b 的代码"
cfg = ts.merge(ts.DEFAULT_CONFIG, json.loads(sys.argv[2]))
s = ts.Scheduler(cfg)
out = {"submit": [], "get": {}}
for op in json.loads(sys.argv[3]):
    if op[0] == "submit":
        out["submit"].append(s.submit(op[1])[0])
    elif op[0] == "health":
        s.refresh_health(time.time(), force=True)
    elif op[0] == "tick":
        s.tick()
    elif op[0] == "get":
        out["get"][op[1]] = s.get_job(op[1])
    elif op[0] == "validate":                    # 旧版 HTTP 入口在 submit 之前做的 schema 校验（不过就回 400，不入库）
        import tow_api as ta
        assert ta.__file__.startswith(legacy), ta.__file__
        out.setdefault("validate", []).append(ta.Schema().validate(op[1], "JobRequest"))
s.store.db.close()
print(json.dumps(out))
"""


class LegacyCompat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tow-compat-")
        self.db = os.path.join(self.tmp, "scheduler.sqlite3")
        self.fake = fake_backend.FakeBackend(instance="phone-a", run_s=30.0, max_concurrency=1)
        self.fake_srv = tow_api.start_server(self.fake, "127.0.0.1", 0, [sf.WORKER_TOKEN])
        self.worker = {"name": "phone-a", "url": "http://127.0.0.1:%d" % self.fake_srv.server_address[1], "token": sf.WORKER_TOKEN}

    def tearDown(self):
        self.fake_srv.shutdown()
        self.fake_srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cfg(self, **over):
        c = {"db": self.db, "workers": [self.worker], "path_map": sf.PATH_MAP, "http_timeout_s": 5.0, "retry_backoff_s": 0}
        c.update(over)
        return c

    def legacy(self, ops, **cfg_over):
        p = subprocess.run([sys.executable, "-I", "-c", RUNNER, LEGACY, json.dumps(self.cfg(**cfg_over)), json.dumps(ops)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=False)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        return json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])

    def new_db_with_held_job(self):
        """新版建库：held-1 因电量中止 2 次被挂起，plain-1 普通排队。"""
        s = tow_scheduler.Scheduler(tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, self.cfg(max_power_aborts=2)))
        s.submit(sf.request("held-1", name="Held (2020)"))
        time.sleep(1.1)                                     # created_at 精确到秒：held-1 比 plain-1 早
        s.submit(sf.request("plain-1", name="Plain (2021)"))
        for n in (1, 2):
            s.store.x("UPDATE jobs SET state='running', assigned_to='phone-a', worker_job_id=?, dispatches=? WHERE id='held-1'",
                      ("held-1.d%d" % n, n))
            row = s.store.q("SELECT * FROM jobs WHERE id='held-1'")[0]
            s._failed_remote(row, {"code": "battery_low", "message": "电量 30%", "retryable": True}, time.time())
        held = s.get_job("held-1")
        self.assertEqual((held["state"], held["hold"]["stops"]), ("queued", 2))
        s.store.db.close()

    def test_legacy_frozen_opens_new_db_and_does_not_dispatch(self):       # ⑥
        self.new_db_with_held_job()
        out = self.legacy([["health"], ["tick"], ["tick"], ["get", "held-1"], ["get", "plain-1"]], paused=True)
        held, plain = out["get"]["held-1"], out["get"]["plain-1"]
        self.assertEqual((held["state"], plain["state"]), ("queued", "queued"))
        self.assertNotIn("hold", held, "旧版不认识挂起，就是普通的排队任务")
        self.assertEqual(held["error"]["code"], "battery_low")
        self.assertEqual(self.fake.submits, [], "冻结（paused）的旧版不派单")

    def test_legacy_opens_new_db_and_sees_plain_queued(self):              # ③
        self.new_db_with_held_job()
        out = self.legacy([["health"], ["tick"], ["get", "held-1"], ["get", "plain-1"]])
        self.assertEqual(out["get"]["plain-1"]["state"], "queued")
        # 不冻结的旧版把挂起的任务当普通排队任务派出去（按提交时间，它排在前面）：所以回退要先冻结
        self.assertEqual(out["get"]["held-1"]["state"], "running")
        self.assertEqual([r["id"] for r in self.fake.submits], ["held-1.d3"])

    def test_new_scheduler_opens_legacy_db(self):                         # ④
        out = self.legacy([["submit", sf.request("old-1", name="Old (2019)")],
                           ["submit", sf.request("old-2", name="Old (2018)")], ["get", "old-1"]], paused=True)
        self.assertEqual(out["submit"], [202, 202])
        s = tow_scheduler.Scheduler(tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, self.cfg()))
        try:
            self.assertEqual(s.get_job("old-1")["request"], out["get"]["old-1"]["request"])
            self.assertEqual(s.get_job("old-2")["state"], "queued")
            self.assertEqual(s.list_holds(), {"holds": []})
            self.assertEqual((s.drain_status()["queued"], s.drain_status()["held"]), (2, 0))
            s.refresh_health(time.time(), force=True)
            s.dispatch(time.time())
            self.assertEqual(s.get_job("old-1")["state"], "running")
            self.assertEqual(len(self.fake.submits), 1)
        finally:
            s.store.db.close()


    def test_legacy_rejects_duration_hint_then_accepts_same_id_without_it(self):     # 回退调度、插件仍是 0.2.0.0
        # 旧版 schema 不认识 source.duration_s：校验不过（HTTP 400，不入库）。0.2.0.0 插件收到 400 就去掉片长、
        # 用同一个 id 再交一次（HttpTranscodeServiceTests.SubmitRetriesWithoutDurationOn400）；旧版照常接
        with_hint = sf.request("rb-1", name="Rb (2020)")
        with_hint["source"]["duration_s"] = 7200.0
        plain = sf.request("rb-1", name="Rb (2020)")
        out = self.legacy([["validate", with_hint], ["validate", plain], ["submit", plain], ["get", "rb-1"]], paused=True)
        self.assertEqual(len(out["validate"][0]), 1, out["validate"])
        self.assertIn("duration_s", out["validate"][0][0])
        self.assertEqual(out["validate"][1], [])
        self.assertEqual(out["submit"], [202])
        self.assertEqual(out["get"]["rb-1"]["state"], "queued")
        # 再升回新版：插件带片长重交同一个 id，算同一份请求
        s = tow_scheduler.Scheduler(tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, self.cfg(paused=True)))
        try:
            self.assertEqual(s.submit(with_hint)[0], 200)
        finally:
            s.store.db.close()


    def test_rollback_after_new_scheduler_took_job_with_duration(self):                # 审查：新版带片长接单、应答丢了，带库回退
        # 新版接了带片长的 nb-1（插件没收到应答），然后带着库回退到旧版。插件用同一个 id 重交：带片长 → 旧版 400；
        # 去掉片长再交 → 旧版拿库里那份逐字比较，相同，回 200 找回原任务（不是 409）
        with_hint = sf.request("nb-1", name="Nb (2020)")
        with_hint["source"]["duration_s"] = 7200.0
        plain = sf.request("nb-1", name="Nb (2020)")
        s = tow_scheduler.Scheduler(tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, self.cfg(paused=True)))
        try:
            self.assertEqual(s.submit(with_hint)[0], 202)
        finally:
            s.store.db.close()
        out = self.legacy([["validate", with_hint], ["validate", plain], ["submit", plain], ["get", "nb-1"]], paused=True)
        self.assertIn("duration_s", out["validate"][0][0])
        self.assertEqual(out["validate"][1], [])
        self.assertEqual(out["submit"], [200], "旧版认出是同一份请求，找回原任务")
        self.assertEqual(out["get"]["nb-1"]["state"], "queued")
        self.assertEqual(out["get"]["nb-1"]["request"], plain)
        # 再升回新版：片长还在（另存的表旧版不动），带片长重交照样 200
        s = tow_scheduler.Scheduler(tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, self.cfg(paused=True)))
        try:
            status, job = s.submit(with_hint)
            self.assertEqual((status, job["request"]["source"]["duration_s"]), (200, 7200.0))
        finally:
            s.store.db.close()


if __name__ == "__main__":
    unittest.main()
