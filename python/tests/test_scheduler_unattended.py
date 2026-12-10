"""调度服务的无人值守改动（M-747）：
- C6 电源 / 读数中止不算失败次数、单独计次、同优先级往后排、到上限挂起、人工放回、挂起不影响 drain；
- C5 派单前查成品目录剩余空间；
- C1 读数转发：phone-metrics -> 调度服务 -> worker（POST /v1/device），状态和暂停 / 恢复推送的管理接口。"""

import json
import os
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fake_backend
import scheduler_fixture as sf
import tow_api
import tow_scheduler
import tow_worker
import worker_fixture

TERMINAL = ("succeeded", "failed", "cancelled")
SCHEMA = tow_api.Schema()
V1_STATES = SCHEMA.doc["components"]["schemas"]["Job"]["properties"]["state"]["enum"]


def _wait(pred, timeout=10.0, what="条件"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.03)
    raise AssertionError("等不到%s" % what)


class PowerFake(fake_backend.FakeBackend):
    """名字里带 Low 的片在 power_fail 打开时每次都被 worker 中止（code 可配，可重试），其它片正常跑完。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.power_fail = "battery_low"

    def submit(self, request):
        out = super().submit(request)
        if out[0] == 202 and "Low" in request["source"]["path"] and self.power_fail:
            with self.lock:
                self.fail_plan[request["id"]] = (self.power_fail, True)
        return out


def runs(fake):
    return ["low" if "Low" in r["source"]["path"] else r["output"]["basename"].split(" ")[0] for r in fake.submits]


class PowerAborts(unittest.TestCase):
    def setUp(self):
        self.env = sf.Env(n_workers=1, fake_cls=PowerFake, max_power_aborts=2)
        self.fake = self.env.fakes["phone-a"]

    def tearDown(self):
        self.env.cleanup()

    def test_abort_gives_way_then_holds_then_release(self):
        # ① A 中止一次后，同优先级、提交更晚的 B 先派
        self.env.client.submit(sf.request("low-1", name="Low (2020)"))
        _wait(lambda: self.fake.submits, what="A 派出去")
        self.env.client.submit(sf.request("b-1", name="B (2021)"))
        b = self.env.wait("b-1", lambda j: j["state"] in TERMINAL)
        self.assertEqual(b["state"], "succeeded")
        self.assertEqual(runs(self.fake)[:2], ["low", "B"], runs(self.fake))
        # ② A 第 2 次中止后挂起：对外仍是 queued，带 hold；后面的任务照常派
        a = self.env.wait("low-1", lambda j: "hold" in j)
        self.assertEqual(a["state"], "queued")
        self.assertEqual((a["hold"]["reason"], a["hold"]["stops"]), ("battery_low", 2))
        self.assertEqual(a["error"]["code"], "battery_low", "上次中止的原因照样在 error 里")
        self.assertEqual(SCHEMA.validate(a, "Job"), [])
        self.assertEqual(a["attempts"], 2)
        self.assertEqual(self.env.sched.store.q("SELECT attempts FROM jobs WHERE id='low-1'")[0]["attempts"], 0,
                         "电源中止不算失败次数")
        self.env.client.submit(sf.request("c-1", name="C (2022)"))
        self.assertEqual(self.env.wait("c-1", lambda j: j["state"] in TERMINAL)["state"], "succeeded")
        time.sleep(0.3)
        self.assertEqual(runs(self.fake).count("low"), 2, "挂起后不再自动派")
        holds = self.env.admin.holds()
        self.assertEqual(SCHEMA.validate(holds, "HoldList"), [])
        self.assertEqual([(h["id"], h["stops"], h["basename"]) for h in holds["holds"]],
                         [("low-1", 2, "Low (2020) - 2160p HEVC HDR10")])
        # ③ 人工放回：任务回到队列（计数清零），这次电量正常就跑完
        self.fake.power_fail = None
        released = self.env.admin.release_hold("low-1")
        self.assertEqual(SCHEMA.validate(released, "Job"), [])
        self.assertNotIn("hold", released)
        self.assertEqual(self.env.wait("low-1", lambda j: j["state"] in TERMINAL)["state"], "succeeded")
        self.assertEqual(self.env.admin.holds(), {"holds": []})
        self.assertEqual(runs(self.fake).count("low"), 3)

    def test_device_stale_counts_the_same_way(self):
        self.fake.power_fail = "device_stale"
        self.env.client.submit(sf.request("low-2", name="Low (2023)"))
        a = self.env.wait("low-2", lambda j: "hold" in j)
        self.assertEqual((a["state"], a["hold"]["reason"], a["hold"]["stops"]), ("queued", "device_stale", 2))

    def test_release_unknown_or_not_held_is_404(self):
        status, body = self.env.admin.call("DELETE", "/v1/admin/holds/nope")
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
        self.env.client.submit(sf.request("ok-1", name="Ok (2020)"))
        status, _ = self.env.admin.call("DELETE", "/v1/admin/holds/ok-1")
        self.assertEqual(status, 404)
        status, _ = self.env.client.call("GET", "/v1/admin/holds")
        self.assertEqual(status, 403, "调用方令牌不能看挂起清单")
        status, _ = self.env.client.call("DELETE", "/v1/admin/holds/ok-1")
        self.assertEqual(status, 403)

    def test_cancel_held_job_clears_hold(self):
        self.env.client.submit(sf.request("low-3", name="Low (2024)"))
        self.env.wait("low-3", lambda j: "hold" in j)
        job = self.env.client.cancel("low-3")
        self.assertEqual(job["state"], "cancelled")
        self.assertNotIn("hold", job)
        self.assertEqual(self.env.admin.holds(), {"holds": []})

    def test_limit_zero_never_holds(self):
        self.env.sched.cfg["max_power_aborts"] = 0
        self.env.client.submit(sf.request("low-4", name="Low (2025)"))
        _wait(lambda: len(self.fake.submits) >= 4, what="不挂起、一直重排")
        self.assertNotIn("hold", self.env.client.get("low-4"))
        self.env.client.cancel("low-4")


class HeldAndDrain(unittest.TestCase):
    def setUp(self):
        self.env = sf.Env(n_workers=1, fake_cls=PowerFake, max_power_aborts=2)

    def tearDown(self):
        self.env.cleanup()

    def test_held_does_not_block_drained(self):           # ④
        self.env.client.submit(sf.request("low-5", name="Low (2026)"))
        self.env.wait("low-5", lambda j: "hold" in j)
        status = self.env.admin.drain("M-747 演练")
        st = _wait(lambda: (lambda s: s if s["drained"] else None)(self.env.admin.drain_status()), what="drained")
        self.assertEqual((st["queued"], st["held"], st["running"]), (1, 1, 0))
        self.assertEqual(SCHEMA.validate(st, "DrainStatus"), [])
        self.assertTrue(status["draining"])


class Ordering(unittest.TestCase):
    """⑤ 过热次数和电源 / 读数中止次数分开记，排序时相加：同优先级里被打断少的先派。"""

    def setUp(self):
        self.env = sf.Env(n_workers=1)
        self.sched = self.env.sched
        self.sched.stop_event.set()
        self.sched.kick.set()
        time.sleep(0.2)

    def tearDown(self):
        self.env.cleanup()

    def add(self, job_id, created, priority=0):
        req = sf.request(job_id, name=job_id, priority=priority)
        self.sched.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at) VALUES (?,?,?,?,?)",
                           (job_id, json.dumps(req), "queued", created, created))

    def order(self):
        rows = self.sched.store.q("SELECT * FROM jobs WHERE state='queued'")
        return [r["id"] for r in sorted(rows, key=self.sched._dispatch_key(rows))]

    def test_combined_counts(self):
        self.add("a", "2026-12-10T00:00:01Z")
        self.add("b", "2026-12-10T00:00:02Z")
        self.add("c", "2026-12-10T00:00:03Z")
        self.add("d", "2026-12-10T00:00:04Z")
        self.add("p", "2026-12-10T00:00:05Z", priority=5)
        self.sched._record_thermal("a", 1, time.time())
        self.sched.store.x("INSERT INTO power_aborts (job_id, n, last, reason) VALUES ('b', 1, 0, 'battery_low')")
        self.sched._record_thermal("c", 1, time.time())
        self.sched.store.x("INSERT INTO power_aborts (job_id, n, last, reason) VALUES ('c', 1, 0, 'device_stale')")
        # p 优先级高，先派；d 没被打断过；a（过热 1）和 b（电源 1）都是 1 次，按提交时间；c 两种各 1 次，最后
        self.assertEqual(self.order(), ["p", "d", "a", "b", "c"])
        self.assertEqual(self.sched._thermal_stops("b"), 0, "两种次数分开记")
        self.assertEqual(self.sched._power_aborts("a"), 0)

    def test_release_restores_normal_order(self):              # 放回后按正常顺序排
        self.add("x", "2026-12-10T00:00:01Z")
        self.add("y", "2026-12-10T00:00:02Z")
        self.sched.store.x("INSERT INTO power_aborts (job_id, n, last, reason) VALUES ('x', 2, 0, 'battery_low')")
        self.sched.store.x("INSERT INTO holds (job_id, reason, since, stops) VALUES ('x', 'battery_low', '2026-12-10T01:00:00Z', 2)")
        self.assertEqual(self.order(), ["y", "x"])
        self.sched.release_hold("x")
        self.assertEqual(self.sched._power_aborts("x"), 0)
        self.assertEqual(self.order(), ["x", "y"])


class PowerAbortTransaction(unittest.TestCase):
    """重排、计次、挂起在同一个事务里：写挂起失败时任务仍是这次派发、计数不变，下一轮再看到这次中止只计一次。"""

    def setUp(self):
        self.env = sf.Env(n_workers=1, max_power_aborts=1)
        self.sched = self.env.sched
        self.sched.stop_event.set()
        self.sched.kick.set()
        time.sleep(0.2)

    def tearDown(self):
        self.env.cleanup()

    def test_rollback(self):
        now = tow_api.utc_now()
        self.sched.store.x("INSERT INTO jobs (id, request, state, created_at, updated_at, assigned_to, worker_job_id, dispatches) "
                           "VALUES (?,?,?,?,?,?,?,?)", ("pa-1", json.dumps(sf.request("pa-1")), "running", now, now, "phone-a", "pa-1.d1", 1))
        row = self.sched.store.q("SELECT * FROM jobs WHERE id='pa-1'")[0]
        err = {"code": "battery_low", "message": "低电", "retryable": True}
        store = self.sched.store
        orig = store.x

        def boom(sql, args=()):
            if sql.startswith("INSERT OR REPLACE INTO holds"):
                raise tow_scheduler.sqlite3.OperationalError("disk I/O error")
            return orig(sql, args)
        store.x = boom
        try:
            with self.assertRaises(tow_scheduler.sqlite3.OperationalError):
                self.sched._failed_remote(row, err, time.time())
        finally:
            store.x = orig
        job = store.q("SELECT state, worker_job_id FROM jobs WHERE id='pa-1'")[0]
        self.assertEqual((job["state"], job["worker_job_id"]), ("running", "pa-1.d1"))
        self.assertEqual(self.sched._power_aborts("pa-1"), 0)
        self.sched._failed_remote(row, err, time.time())
        self.assertEqual(self.sched._power_aborts("pa-1"), 1)
        self.assertEqual(self.sched.get_job("pa-1")["hold"]["stops"], 1)
        self.sched._failed_remote(row, err, time.time())
        self.assertEqual(self.sched._power_aborts("pa-1"), 1, "同一次派发的中止再报一次不重复计")


class Space(unittest.TestCase):
    """C5：派单前查成品目录剩余空间（门槛 + 预估成品大小），不够就留在队里。
    预估 = 目标音视频码率 × 原片时长 × 1.05（不看原片大小）；请求没给时长按 space.unknown_duration_s 估。"""

    MIN_FREE = 1000

    def setUp(self):
        self.env = sf.Env(n_workers=1, space={"min_free_bytes": self.MIN_FREE, "unknown_duration_s": 3600})
        self.free = [10 ** 15]
        self.seen = []

        def usage(path):
            self.seen.append(path)
            return types.SimpleNamespace(total=10 ** 16, used=0, free=self.free[0])
        self.env.sched.disk_usage = usage

    def tearDown(self):
        self.env.cleanup()

    def req(self, job_id, duration=None, size=None):
        r = sf.request(job_id, name=job_id.upper())          # 目标 35000 + 384 kbps
        if duration is not None:
            r["source"]["duration_s"] = duration
        if size is not None:
            r["source"]["size_bytes"] = size
        return r

    def estimate(self, duration):
        return tow_api.estimate_output_bytes(sf.request("x")["target"], duration)

    def test_estimate_formula(self):
        # 两小时、目标 35 Mbps 视频 + 384 kbps 音频：约 33.4 GB（审查举例：15 Mbps 的原片只有约 13.5 GB）
        self.assertEqual(self.estimate(7200), int(35384 * 1000 / 8 * 7200 * 1.05))
        self.assertGreater(self.estimate(7200), 33 * 10 ** 9)
        req = self.req("e-1")
        self.assertEqual(tow_scheduler.estimate_output(req, {"unknown_duration_s": 14400}), self.estimate(14400))
        self.assertEqual(tow_scheduler.estimate_output(self.req("e-2", duration=60), {}), self.estimate(60))

    def test_target_bigger_than_source_waits(self):
        # 原片 15 Mbps、两小时 ≈ 13.5 GB；成品按 35 Mbps 估 ≈ 33.4 GB。剩余空间介于两者之间：不派
        source_size = int(15000 * 1000 / 8 * 7200)
        self.free[0] = self.MIN_FREE + source_size + 10 ** 9
        self.assertLess(self.free[0], self.MIN_FREE + self.estimate(7200))
        self.env.client.submit(self.req("sp-1", duration=7200, size=source_size))
        time.sleep(0.4)
        self.assertEqual(self.env.client.get("sp-1")["state"], "queued", "剩余 < 门槛 + 预估成品，不派")
        self.assertEqual(self.env.fakes["phone-a"].submits, [])
        self.assertEqual(self.seen[-1], "/media/videostation/Movie/SP-1", "local_path_map 为空：同一路径")
        self.free[0] = self.MIN_FREE + self.estimate(7200)
        self.assertEqual(self.env.wait("sp-1", lambda j: j["state"] in TERMINAL)["state"], "succeeded")
        sent = self.env.fakes["phone-a"].submits[0]
        self.assertNotIn("duration_s", sent["source"], "片长只给调度服务估空间用，不转给 worker")
        self.assertEqual(sent["source"]["size_bytes"], source_size)

    def test_unknown_duration_uses_configured_hours(self):
        # 没给片长：按 unknown_duration_s（这里 1 小时）估
        self.free[0] = self.MIN_FREE + self.estimate(3600) - 1
        self.env.client.submit(self.req("sp-3"))
        time.sleep(0.4)
        self.assertEqual(self.env.client.get("sp-3")["state"], "queued")
        self.free[0] = self.MIN_FREE + self.estimate(3600)
        self.assertEqual(self.env.wait("sp-3", lambda j: j["state"] in TERMINAL)["state"], "succeeded")

    def test_short_job_can_go_while_long_one_waits(self):
        self.free[0] = self.MIN_FREE + self.estimate(600)
        self.env.client.submit(self.req("long-1", duration=7200))
        self.env.client.submit(self.req("short-1", duration=600))
        self.assertEqual(self.env.wait("short-1", lambda j: j["state"] in TERMINAL)["state"], "succeeded")
        self.assertEqual(self.env.client.get("long-1")["state"], "queued")

    def test_unknown_space_does_not_dispatch(self):
        def broken(_path):
            raise FileNotFoundError("no mount")
        self.env.sched.disk_usage = broken
        self.env.client.submit(self.req("sp-2", duration=10))
        time.sleep(0.4)
        self.assertEqual(self.env.client.get("sp-2")["state"], "queued")

    def test_off_by_default(self):
        self.assertEqual(tow_scheduler.DEFAULT_CONFIG["space"]["min_free_bytes"], 0)

    def stored_request(self, job_id):
        return json.loads(self.env.sched.store.q("SELECT request FROM jobs WHERE id=?", (job_id,))[0]["request"])

    def test_same_id_retry_with_or_without_duration_is_same_job(self):
        # 片长只是估空间的提示，不参与「同一个 id 是不是同一份请求」的比较（审查：升级插件后重交不能 409）
        self.free[0] = 0                                    # 都留在队里，状态好判断
        call = self.env.client.call
        self.assertEqual(call("POST", "/v1/jobs", self.req("h-1"))[0], 202)                  # 旧版插件：没有片长
        status, job = call("POST", "/v1/jobs", self.req("h-1", duration=7200))               # 升级后带片长重交
        self.assertEqual((status, job["id"], job["state"]), (200, "h-1", "queued"), job)
        self.assertEqual(job["request"]["source"]["duration_s"], 7200, "补记的片长另存，回显时补回")
        self.assertNotIn("duration_s", self.stored_request("h-1")["source"])
        status, job = call("POST", "/v1/jobs", self.req("h-2", duration=7200))               # 反过来：先带后不带
        self.assertEqual((status, job["request"]["source"]["duration_s"]), (202, 7200), "原样回显请求")
        self.assertEqual(call("POST", "/v1/jobs", self.req("h-2"))[0], 200)
        self.assertEqual(call("POST", "/v1/jobs", self.req("h-2", duration=60))[0], 200)
        self.assertEqual(self.env.client.get("h-2")["request"]["source"]["duration_s"], 7200, "以第一次的片长为准")
        changed = self.req("h-2", duration=7200)
        changed["target"]["video"]["bitrate_kbps"] = 20000                                   # 别的字段不同：仍是 409
        status, err = call("POST", "/v1/jobs", changed)
        self.assertEqual((status, err["error"]["code"]), (409, "id_conflict"))
        self.assertEqual(self.env.fakes["phone-a"].submits, [])

    def test_duration_stored_apart_from_request(self):
        # jobs.request 不带片长（带库回退到旧版时，插件去掉片长重交要能和库里这份逐字相同），片长另存 job_hints；
        # 估空间时用另存的片长（只按 unknown_duration_s 估的话，这里两个都派不出去）
        self.free[0] = self.MIN_FREE + self.estimate(600)
        self.env.client.submit(self.req("hs-1", duration=600))
        stored = self.stored_request("hs-1")
        self.assertNotIn("duration_s", stored["source"])
        self.assertTrue(tow_api.same_request(stored, self.req("hs-1")))
        self.assertEqual(self.env.wait("hs-1", lambda j: j["state"] in TERMINAL)["state"], "succeeded")
        self.env.sched.store.x("UPDATE jobs SET updated_at='2000-01-01T00:00:00Z' WHERE id='hs-1'")
        self.env.sched.prune(time.time())
        self.assertEqual(self.env.sched.store.q("SELECT * FROM job_hints WHERE job_id='hs-1'"), [], "任务清掉后片长也清掉")

    def test_without_hints_does_not_touch_input(self):
        r = self.req("h-3", duration=5)
        self.assertNotIn("duration_s", tow_scheduler.without_hints(r)["source"])
        self.assertEqual(r["source"]["duration_s"], 5)


# ---------------------------------------------------------------- C1 读数转发

class FakeMetrics:
    """假的 phone-metrics：GET 任意路径都回 self.snapshot（None 时回 503）。"""

    def __init__(self):
        self.snapshot = None
        self.hits = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                outer.hits += 1
                if outer.snapshot is None:
                    self.send_response(503)
                    self.end_headers()
                    return
                data = json.dumps(outer.snapshot).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/api/v1/phones/mouse-mi-14" % self.srv.server_address[1]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def snapshot(collected="2026-12-10T08:00:00.123Z", age=4, level=78, plugged=("usb",), fresh=True, temp=33.5):
    return {
        "name": "mouse-mi-14", "addr": "x", "online": fresh, "fresh": fresh, "age_seconds": age, "collected_at": collected,
        "last_error": None,
        "battery": {"level_percent": level, "status_code": 4, "status": "not_charging", "charging": False,
                    "plugged": list(plugged), "temperature_celsius": temp, "voltage_volts": 4.3,
                    "current_amperes": None, "ibat_raw_amperes": None} if fresh else None,
        "thermal": {"status_code": 0, "status": "none", "cpu_max_celsius": 52.1, "gpu_max_celsius": 48.0,
                    "skin_max_celsius": None, "sensors": []} if fresh else None,
    }


class MetricsToReport(unittest.TestCase):
    def test_converts_snapshot(self):
        rep, why = tow_scheduler.metrics_to_report(snapshot(), 0.5)
        self.assertIsNone(why)
        self.assertEqual(rep, {"collected_at": "2026-12-10T08:00:00.123Z", "age_s": 4.5, "battery_temp_c": 33.5,
                               "battery_level": 78, "charging": False, "plugged": ["usb"], "cpu_temp_c": 52.1,
                               "thermal_status": 0})
        self.assertEqual(SCHEMA.validate(rep, "DeviceReport"), [])

    def test_not_fresh_is_not_forwarded(self):
        rep, why = tow_scheduler.metrics_to_report(snapshot(fresh=False, age=200))
        self.assertIsNone(rep)
        self.assertIn("fresh=false", why)

    def test_bad_shapes(self):
        self.assertIsNone(tow_scheduler.metrics_to_report([])[0])
        self.assertIsNone(tow_scheduler.metrics_to_report(dict(snapshot(), collected_at=None))[0])
        self.assertIsNone(tow_scheduler.metrics_to_report(dict(snapshot(), age_seconds=None))[0])
        rep, _ = tow_scheduler.metrics_to_report(dict(snapshot(), collected_at="2026-12-10T08:00:00+00:00"))
        self.assertEqual(rep["collected_at"], "2026-12-10T08:00:00Z")
        odd = snapshot()
        odd["battery"]["plugged"] = ["usb", "magic"]
        odd["battery"]["level_percent"] = 150
        rep, _ = tow_scheduler.metrics_to_report(odd)
        self.assertEqual((rep["plugged"], rep["battery_level"]), (["usb"], None))


class Relay(unittest.TestCase):
    """端到端：假 phone-metrics -> 调度服务 relay_metrics -> 真 worker（push 模式）。"""

    def setUp(self):
        self.metrics = FakeMetrics()
        self.wenv = worker_fixture.Env(device={"source": "push", "stale_s": 90.0, "min_level_start": 60,
                                               "min_level_stop": 30, "require_plugged": True})
        self.worker, self.wsrv = tow_worker.start(self.wenv.cfg, tokens=[sf.WORKER_TOKEN])
        self.wurl = "http://127.0.0.1:%d" % self.wsrv.server_address[1]
        self.t = [1000.0]
        self.worker.clock = lambda: self.t[0]
        # 起服务时先不配 metrics_url（不起后台取数线程，免得和测试抢着推），起来后再配上，由测试直接调 relay_metrics
        self.env = sf.Env(n_workers=0, workers=[{"name": "mouse-mi-14", "url": self.wurl, "token": sf.WORKER_TOKEN}],
                          metrics={"timeout_s": 2.0})
        self.sched = self.env.sched
        self.sched.workers["mouse-mi-14"].metrics_url = self.metrics.url
        self.wc = tow_api.Client(self.wurl, sf.WORKER_TOKEN)

    def tearDown(self):
        self.env.cleanup()
        with self.worker.lock:
            self.worker.stopping = True
            self.worker.wake.notify_all()
        self.wsrv.shutdown()
        self.wsrv.server_close()
        self.wenv.cleanup()
        self.metrics.close()

    def relay(self):
        self.sched.relay_metrics()
        st = self.env.admin.workers_status()
        self.assertEqual(SCHEMA.validate(st, "WorkersRelayStatus"), [], st)
        return st["workers"][0]

    def test_cold_then_forwarded_then_duplicate(self):
        caps = self.wc.capabilities()
        self.assertFalse(caps["accepting"])
        self.assertIn("device_unknown", caps["health_reasons"])
        self.metrics.snapshot = snapshot()
        st = self.relay()
        self.assertEqual((st["fresh"], st["fetch_error"], st["push_error"]), (True, None, None))
        self.assertEqual(st["readings"]["battery_temp_c"], 33.5)
        self.assertTrue(st["push_result"]["accepted"])
        caps = self.wc.capabilities()
        self.assertTrue(caps["accepting"], caps)
        dev = caps["device"]
        self.assertEqual((dev["battery_level"], dev["battery_temp_c"], dev["plugged"], dev["source"], dev["stale"]),
                         (78, 33.5, ["usb"], "push", False))
        # 源端没有新采样，同一份再推一次：worker 不续期
        st = self.relay()
        self.assertEqual((st["push_result"]["accepted"], st["push_result"]["reason"]), (False, "not_newer"))
        # 调度服务转出的 capabilities.workers[].device 带上了新字段
        self.sched.refresh_health(time.time(), force=True)
        agg = self.env.client.capabilities()
        self.assertEqual(SCHEMA.validate(agg, "Capabilities"), [])
        self.assertEqual(agg["workers"][0]["device"]["plugged"], ["usb"])

    def test_pause_push_makes_worker_stale_and_resume_recovers(self):
        self.metrics.snapshot = snapshot(age=0)
        self.relay()
        paused = self.env.admin.pause_push("mouse-mi-14")
        self.assertFalse(paused["push_enabled"])
        self.assertEqual(SCHEMA.validate(paused, "WorkerRelay"), [])
        pushed_at = paused["last_push_at"]
        self.metrics.snapshot = snapshot(collected="2026-12-10T08:00:30.000Z", age=0)
        st = self.relay()
        self.assertEqual(st["last_push_at"], pushed_at, "暂停期间照样取数，但不推")
        self.assertEqual(st["collected_at"], "2026-12-10T08:00:30.000Z")
        self.t[0] += 90
        self.assertIn("device_stale", self.wc.capabilities()["health_reasons"])
        self.assertTrue(self.env.admin.resume_push("mouse-mi-14")["push_enabled"])
        self.metrics.snapshot = snapshot(collected="2026-12-10T08:02:00.000Z", age=1)
        self.assertTrue(self.relay()["push_result"]["accepted"])
        self.assertTrue(self.wc.capabilities()["accepting"])

    def test_not_fresh_and_unreachable_are_only_logged(self):
        self.metrics.snapshot = snapshot(fresh=False, age=300)
        st = self.relay()
        self.assertEqual((st["fresh"], st["push_result"]), (False, None))
        self.assertIn("fresh=false", st["fetch_error"])
        self.metrics.snapshot = None             # phone-metrics 回 503
        st = self.relay()
        self.assertIn("取不到 phone-metrics", st["fetch_error"])
        self.assertIn("device_unknown", self.wc.capabilities()["health_reasons"])

    def test_push_failure_is_recorded(self):
        self.metrics.snapshot = snapshot()
        self.sched.workers["mouse-mi-14"].client = tow_api.Client("http://127.0.0.1:9", sf.WORKER_TOKEN, timeout=1.0)
        st = self.relay()
        self.assertIn("推不到 worker", st["push_error"])
        self.assertIsNone(st["push_result"])

    def test_admin_routes(self):
        status, body = self.env.admin.call("DELETE", "/v1/admin/workers/nope/push")
        self.assertEqual((status, body["error"]["code"]), (404, "not_found"))
        status, _ = self.env.client.call("GET", "/v1/admin/workers")
        self.assertEqual(status, 403)
        status, _ = self.env.admin.call("PUT", "/v1/admin/workers/mouse-mi-14/push")
        self.assertEqual(status, 405)
        status, _ = self.env.client.call("POST", "/v1/device", {})
        self.assertEqual(status, 404, "调度服务自己不收读数推送")

    def test_worker_without_metrics_url_is_listed_but_not_polled(self):
        st = self.env.admin.workers_status()
        self.assertEqual(st["workers"][0]["metrics_url"], self.metrics.url)
        self.sched.workers["mouse-mi-14"].metrics_url = None
        self.sched.relay_metrics()
        self.assertEqual(self.metrics.hits, 0)


class RelayThread(unittest.TestCase):
    """配了 metrics_url 的 worker：起服务时就起取数线程，按 poll_s 取；worker 不在也不影响。"""

    def test_thread_polls(self):
        metrics = FakeMetrics()
        metrics.snapshot = snapshot()
        env = sf.Env(n_workers=0, workers=[{"name": "mi", "url": "http://127.0.0.1:9", "token": sf.WORKER_TOKEN,
                                            "metrics_url": metrics.url}], metrics={"poll_s": 0.1, "timeout_s": 1.0})
        try:
            _wait(lambda: metrics.hits >= 2, what="后台取数")
            st = env.admin.workers_status()["workers"][0]
            self.assertTrue(st["fresh"])
            self.assertIn("推不到 worker", st["push_error"])
        finally:
            env.cleanup()
            metrics.close()


class AdminWithoutToken(unittest.TestCase):
    def test_new_admin_routes_are_404_without_admin_token(self):
        env = sf.Env(n_workers=1, admin=False)
        try:
            for method, path in (("GET", "/v1/admin/workers"), ("GET", "/v1/admin/holds"),
                                 ("DELETE", "/v1/admin/holds/x"), ("POST", "/v1/admin/workers/phone-a/push")):
                status, body = env.client.call(method, path)
                self.assertEqual(status, 404, (method, path, body))
        finally:
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
