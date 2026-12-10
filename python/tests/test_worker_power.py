"""worker 的设备读数和电量规则（M-747 C2 / C3）：推送读数、唯一截止点、状态表的每一行和每个转换、跑的过程中中止。"""

import os
import time
import unittest
from unittest import mock

import tow_api
import tow_files
import tow_worker
import worker_fixture
from test_worker_behaviour import TOKEN, Harness

RULES = {"source": "push", "stale_s": 90.0, "min_level_start": 60, "min_level_stop": 30, "require_plugged": True}
WALL = 1796889600.0          # 2026-12-10T08:00:00Z


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % int((t % 1) * 1000)


def report(collected=WALL, age=5.0, level=78, plugged=("usb",), temp=33.5, charging=False, cpu=55.0, status=0):
    return {"collected_at": iso(collected), "age_s": age, "battery_temp_c": temp, "battery_level": level,
            "charging": charging, "plugged": None if plugged is None else list(plugged), "cpu_temp_c": cpu,
            "thermal_status": status}


class Pure(unittest.TestCase):
    def test_plugged_means_ac_or_usb(self):
        self.assertTrue(tow_worker.is_plugged(["usb"]))
        self.assertTrue(tow_worker.is_plugged(["ac", "wireless"]))
        self.assertFalse(tow_worker.is_plugged(["wireless"]))
        self.assertFalse(tow_worker.is_plugged([]))
        self.assertFalse(tow_worker.is_plugged(None))

    def test_iso_epoch(self):
        self.assertEqual(tow_worker.iso_epoch("2026-12-10T08:00:00Z"), WALL)
        self.assertAlmostEqual(tow_worker.iso_epoch("2026-12-10T08:00:00.250Z"), WALL + 0.25)
        for bad in ("2026-12-10 08:00:00", "2026-12-10T08:00:00+08:00", "", None):
            with self.assertRaises(ValueError):
                tow_worker.iso_epoch(bad)

    def test_deadline_counts_from_source_sample(self):
        self.assertEqual(tow_worker.sample_deadline(1000.0, 10, 90), 1080.0)
        self.assertEqual(tow_worker.sample_deadline(1000.0, 95, 90), 995.0)     # 收到时就已经过期
        self.assertEqual(tow_worker.sample_deadline(1000.0, None, 90), 1090.0)

    def sample(self, deadline=100.0, **r):
        readings = {"battery_level": 78, "plugged": ["usb"], "battery_temp_c": 33.0}
        readings.update(r)
        return {"readings": readings, "deadline": deadline}

    def test_gate_rows(self):
        g = lambda s, now=0.0: tow_worker.device_gate(s, now, RULES)    # noqa: E731
        self.assertEqual(g(None), ["device_unknown"])                         # 冷启动
        self.assertEqual(g(self.sample()), [])                                # 正常
        self.assertEqual(g(self.sample(battery_level=60)), [])                # 60 正好够
        self.assertEqual(g(self.sample(battery_level=59)), ["battery_low:59%"])
        self.assertEqual(g(self.sample(plugged=[])), ["unplugged"])
        self.assertEqual(g(self.sample(plugged=["wireless"])), ["unplugged"])
        self.assertEqual(g(self.sample(battery_level=40, plugged=[])), ["battery_low:40%", "unplugged"])
        self.assertEqual(g(self.sample(deadline=100.0), now=100.0), ["device_stale"])
        self.assertEqual(g(self.sample(deadline=100.0), now=99.9), [])

    def test_gate_without_rules_only_needs_a_sample(self):
        off = dict(tow_worker.DEFAULT_CONFIG["device"])
        self.assertEqual(tow_worker.device_gate(self.sample(battery_level=5, plugged=[]), 0.0, off), [])

    def test_abort_rules(self):
        a = lambda s, now=0.0: tow_worker.device_abort(s, now, RULES)   # noqa: E731
        self.assertIsNone(a(self.sample(battery_level=31)))
        self.assertEqual(a(self.sample(battery_level=30))[0], "battery_low")
        self.assertIsNone(a(self.sample(battery_level=50, plugged=[])), "拔电不中止，跑到 ≤ 30% 再停")
        self.assertIsNone(a(self.sample(battery_level=55)), "低于 60 但高于 30：不接新任务，跑着的照常跑")
        self.assertEqual(a(self.sample(deadline=10.0), now=10.0)[0], "device_stale")
        self.assertEqual(a(None)[0], "device_stale")

    def test_missing_items_are_not_a_sample(self):
        m = tow_worker.sample_missing
        full = {"battery_temp_c": 33.0, "battery_level": 70, "plugged": ["usb"]}
        self.assertEqual(m(full, RULES, True), [])
        self.assertEqual(m(dict(full, battery_temp_c=None), RULES, True), ["battery_temp_c"])
        self.assertEqual(m(dict(full, battery_level=None), RULES, True), ["battery_level"])
        self.assertEqual(m(dict(full, plugged=None), RULES, True), ["plugged"])
        self.assertEqual(m(dict(full, battery_level=None, plugged=None), tow_worker.DEFAULT_CONFIG["device"], True), [])


class PushStates(unittest.TestCase):
    """直接调 Worker（不起 HTTP），时钟可控：状态表的每一行、每个转换，以及唯一截止点。"""

    def setUp(self):
        self.env = worker_fixture.Env(device=dict(RULES))
        self.w = tow_worker.Worker(self.env.cfg)
        self.t = [1000.0]
        self.w.clock = lambda: self.t[0]

    def tearDown(self):
        self.env.cleanup()

    def push(self, **kw):
        status, body = self.w.push_device(report(**kw))
        self.assertEqual(status, 200)
        self.assertEqual(tow_api.Schema().validate(body, "DeviceAck"), [], body)
        return body

    def state(self):
        healthy, accepting, reasons = self.w.health(force=True)
        return healthy, accepting, [r for r in reasons if r.startswith(("device_", "battery_low", "unplugged"))]

    def test_cold_start_is_healthy_but_not_accepting(self):
        self.assertEqual(self.state(), (True, False, ["device_unknown"]))
        dev = self.w.device_status()
        self.assertEqual((dev["source"], dev["stale"], dev["collected_at"]), ("push", None, None))
        self.assertEqual(tow_api.Schema().validate(dev, "DeviceStatus"), [])

    def test_push_mode_does_not_read_local_sensors(self):
        # 本机读数命令报 80% / 32°C（fake_sys 的默认值）；push 模式只认推来的读数
        self.push(level=66, temp=35.0)
        dev = self.w.device_status()
        self.assertEqual((dev["battery_level"], dev["battery_temp_c"], dev["plugged"]), (66, 35.0, ["usb"]))
        self.w.health(force=True)
        self.assertEqual(self.w.device_status()["battery_level"], 66)

    def test_normal_row_including_acc_charge_stop(self):
        # acc 在 78% 主动停充：插着 usb、电流不在充电方向（charging=false），照样接任务
        body = self.push(level=78, charging=False, plugged=("usb",))
        self.assertTrue(body["accepted"])
        self.assertEqual(self.state(), (True, True, []))

    def test_low_battery_row_and_back(self):
        self.push(level=59, collected=WALL)
        self.assertEqual(self.state(), (True, False, ["battery_low:59%"]))
        self.push(level=60, collected=WALL + 30)
        self.assertEqual(self.state(), (True, True, []))

    def test_unplugged_row_and_back(self):
        self.push(level=90, plugged=(), collected=WALL)
        self.assertEqual(self.state(), (True, False, ["unplugged"]))
        self.push(level=90, plugged=("ac",), collected=WALL + 30)
        self.assertEqual(self.state(), (True, True, []))
        self.push(level=55, plugged=(), collected=WALL + 60)            # 拔电又低于 60：两条原因都报
        self.assertEqual(self.state(), (True, False, ["battery_low:55%", "unplugged"]))
        self.push(level=55, plugged=("usb",), collected=WALL + 90)      # 插回去，电量不够：只剩电量
        self.assertEqual(self.state(), (True, False, ["battery_low:55%"]))

    def test_stale_row_and_new_sample_resumes(self):            # C3 ③
        self.push(age=10.0)
        self.t[0] += 79
        self.assertEqual(self.state(), (True, True, []))
        self.t[0] += 1                                           # 收到时刻 + (90 − 10)
        self.assertEqual(self.state(), (True, False, ["device_stale"]))
        self.assertTrue(self.w.device_status()["stale"])
        self.push(collected=WALL + 120, age=3.0)
        self.assertEqual(self.state(), (True, True, []))
        self.assertFalse(self.w.device_status()["stale"])

    def test_duplicate_sample_does_not_extend(self):             # C3 ②
        self.push(collected=WALL, age=10.0)
        self.t[0] += 50
        again = self.push(collected=WALL, age=0.0)               # 同一份采样再推一次（年龄写成 0 也不算）
        self.assertEqual((again["accepted"], again["reason"]), (False, "not_newer"))
        self.assertAlmostEqual(again["stale_in_s"], 30.0)
        self.t[0] += 30
        self.assertEqual(self.state()[2], ["device_stale"])

    def test_older_sample_is_ignored(self):
        self.push(collected=WALL + 30)
        older = self.push(collected=WALL, age=0.0)
        self.assertEqual((older["accepted"], older["reason"]), (False, "not_newer"))
        self.assertEqual(self.w.device_status()["collected_at"], iso(WALL + 30))

    def test_already_old_sample_is_stale_at_once(self):          # C3 ④
        body = self.push(age=90.0)
        self.assertTrue(body["accepted"])
        self.assertLessEqual(body["stale_in_s"], 0)
        self.assertEqual(self.state(), (True, False, ["device_stale"]))

    def test_phone_clock_skew_does_not_matter(self):             # C3 ⑤
        # collected_at 用的是手机 / 采集端的时钟，比本机快或慢 10 分钟：截止点只看收到时刻和年龄，结果一样
        results = []
        for skew in (-600, 0, 600):
            w = tow_worker.Worker(self.env.cfg)
            w.clock = lambda: 5000.0
            _, body = w.push_device(report(collected=int(time.time()) + skew, age=20.0))
            results.append((body["accepted"], body["stale_in_s"]))
        self.assertEqual(results, [(True, 70.0)] * 3)

    def test_incomplete_sample_is_not_counted(self):
        # 读不全（例如电量是 null）不能当成「电量够」，也不续期
        self.push(collected=WALL, age=0.0)
        self.t[0] += 60
        body = self.push(collected=WALL + 60, level=None)
        self.assertEqual((body["accepted"], body["reason"]), (False, "incomplete:battery_level"))
        self.t[0] += 30
        self.assertEqual(self.state()[2], ["device_stale"])

    def test_local_mode_rejects_push(self):
        env = worker_fixture.Env()
        try:
            w = tow_worker.Worker(env.cfg)
            with self.assertRaises(tow_api.ApiError) as cm:
                w.push_device(report())
            self.assertEqual(cm.exception.status, 404)
        finally:
            env.cleanup()


class LocalRules(unittest.TestCase):
    """本机读数（source=local）也能用电量规则：dumpsys 的 AC / USB powered 当作 plugged。"""

    def setUp(self):
        self.env = worker_fixture.Env(device={"min_level_start": 60, "min_level_stop": 30, "require_plugged": True})
        self.w = tow_worker.Worker(self.env.cfg)

    def tearDown(self):
        self.env.cleanup()

    def reasons(self):
        return [r for r in self.w.health(force=True)[2] if r.startswith(("device_", "battery_low", "unplugged"))]

    def test_local_readings(self):
        self.env.set_ctl(battery_level=80, ac_powered=True)
        self.assertEqual(self.reasons(), [])
        self.assertEqual(self.w.device_status()["plugged"], ["ac"])
        self.env.set_ctl(battery_level=50, ac_powered=False, usb_powered=False)
        self.assertEqual(self.reasons(), ["battery_low:50%", "unplugged"])
        self.env.set_ctl(battery_level=70, ac_powered=False, usb_powered=True)
        self.assertEqual(self.reasons(), [])

    def test_unreadable_battery_is_not_a_fresh_sample(self):
        self.env.set_ctl(battery_unreadable=True)
        self.assertEqual(self.reasons(), ["device_unknown"])


class PushHarness(Harness):
    cfg_over = {"device": dict(RULES, stale_s=2.0), "thermal": {"poll_s": 0.1}}

    def push(self, **kw):
        status, body = self.c.call("POST", "/v1/device", report(**kw))
        self.assertEqual(status, 200, body)
        return body

    def fresh(self, **kw):
        """一份新采样（采集时间每次都往后走）。"""
        self._n = getattr(self, "_n", 0) + 1
        return self.push(collected=WALL + self._n, age=0.0, **kw)


class PushHttp(PushHarness):
    def test_route_and_validation(self):
        self.assertFalse(self.c.capabilities()["accepting"])
        self.assertIn("device_unknown", self.c.capabilities()["health_reasons"])
        body = self.fresh()
        self.assertTrue(body["accepted"])
        caps = self.c.capabilities()
        self.assertTrue(caps["accepting"], caps)
        self.assertEqual(tow_api.Schema().validate(caps, "Capabilities"), [])
        self.assertEqual(caps["device"]["plugged"], ["usb"])
        bad = report()
        bad["battery_level"] = 101
        status, err = self.c.call("POST", "/v1/device", bad)
        self.assertEqual((status, err["error"]["code"]), (400, "bad_request"))
        status, err = self.c.call("POST", "/v1/device", dict(report(), collected_at="yesterday"))
        self.assertEqual(status, 400)
        status, _ = self.c.call("GET", "/v1/device")
        self.assertEqual(status, 405)
        status, _ = tow_api.Client(self.c.base, "wrong").call("POST", "/v1/device", report())
        self.assertEqual(status, 401)

    def test_cold_worker_rejects_jobs(self):
        status, body, _ = self.submit()
        self.assertEqual((status, body["error"]["code"]), (503, "busy"), body)
        self.assertIn("device_unknown", body["error"]["message"])


class PushAborts(PushHarness):
    def keep_pushing(self, req_id, sample, timeout=20):
        """一边推读数一边等任务结束；sample() 返回这一轮要推的读数参数。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.push(**sample())
            job = self.c.get(req_id)
            if job["state"] in tow_api.TERMINAL_STATES:
                return job
            time.sleep(0.2)
        self.fail("timeout")

    def test_source_stops_updating_aborts_running_job(self):       # C3 ①
        # 推送一直成功，但都是同一份采样（源端停更）：到截止点（2 秒）后 poll_s 内中止
        self.env.set_ctl(slow_seconds=30)
        self.fresh()
        t0 = time.time()
        _, _, req = self.submit(slow=True)
        done = self.keep_pushing(req["id"], lambda: {"collected": WALL + 1, "age": 0.0})
        self.assertIsNotNone(done["started_at"], "任务真的跑起来了")
        self.assertEqual((done["state"], done["error"]["code"], done["error"]["retryable"]), ("failed", "device_stale", True), done)
        self.assertLess(time.time() - t0, 2.0 + 3.0)
        self.assertIn("device_stale", self.c.capabilities()["health_reasons"])

    def test_low_battery_aborts_running_job(self):
        self.env.set_ctl(slow_seconds=30)
        self.fresh(level=70)
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        self.fresh(level=31)
        time.sleep(0.4)
        self.assertEqual(self.c.get(req["id"])["state"], "running", "31% 还不停")
        n = [100]

        def low():
            n[0] += 1
            return {"collected": WALL + n[0], "age": 0.0, "level": 30}
        done = self.keep_pushing(req["id"], low)
        self.assertEqual((done["state"], done["error"]["code"], done["error"]["retryable"]), ("failed", "battery_low", True), done)

    def test_unplugged_keeps_running_job(self):
        self.env.set_ctl(slow_seconds=1.5)
        self.fresh(level=80)
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        n = [200]

        def unplugged():
            n[0] += 1
            return {"collected": WALL + n[0], "age": 0.0, "level": 50, "plugged": ()}
        done = self.keep_pushing(req["id"], unplugged)
        self.assertEqual(done["state"], "succeeded", done)
        reasons = self.c.capabilities()["health_reasons"]
        self.assertIn("unplugged", reasons)
        self.assertIn("battery_low:50%", reasons)


class PostEncodeVerify(PushHarness):
    """编码结束之后（本地校验）读数过期：同样中止（device_stale），不放成品。"""
    cfg_over = {"device": dict(RULES, stale_s=10.0), "thermal": {"poll_s": 0.1}}

    def test_stale_during_verify_aborts(self):
        self.env.set_ctl(slow_seconds=0.5)
        jumped = []
        orig = self.worker._probe

        def probe(path, **kw):
            out = orig(path, **kw)
            if path.endswith(".mp4.part"):          # 校验成品时：源端停更，本机时钟走过截止点
                jumped.append(path)
                self.worker.clock = lambda: time.monotonic() + 1000
            return out
        self.worker._probe = probe
        self.fresh()                                # 一份读数够编码用（stale_s 10 秒，编码 0.5 秒）
        _, _, req = self.submit(slow=True)
        job = self.wait(req["id"])
        self.assertTrue(jumped, "要真的走到校验成品这一步")
        self.assertEqual((job["state"], job["error"]["code"], job["error"]["retryable"]), ("failed", "device_stale", True), job)
        d = self.dir_of(req)
        self.assertFalse([n for n in os.listdir(d) if n.endswith(".mp4") or n.endswith(".part")], os.listdir(d))


    def slow_verify_probe(self, which="--sleep-part"):
        """校验成品（--sleep-part）或读原片（--sleep-source）的 ffprobe 睡 60 秒；返回任务请求和 ffprobe 的 pid。"""
        marker = os.path.join(self.env.tmp, "probe.pid")
        self.worker.cfg["ffprobe"] = list(self.worker.cfg["ffprobe"]) + [which, "60", "--marker", marker]
        self.env.set_ctl(slow_seconds=0.5)
        self.fresh()
        _, _, req = self.submit(slow=True)
        deadline = time.time() + 20
        while not os.path.exists(marker) or not open(marker).read():
            self.assertLess(time.time(), deadline, "校验成品的 ffprobe 没起来")
            time.sleep(0.05)
        return req, int(open(marker).read())

    def assert_probe_aborted(self, req, pid, code, t0):
        job = self.wait(req["id"], timeout=10)
        self.assertLess(time.time() - t0, 10, "ffprobe 还没返回（要睡 60 秒）就该中止")
        self.assertEqual((job["state"], job["error"]["code"], job["error"]["retryable"]), ("failed", code, True), job)
        with self.assertRaises(ProcessLookupError):         # ffprobe 已被杀掉并回收
            os.kill(pid, 0)
        d = self.dir_of(req)
        self.assertFalse([n for n in os.listdir(d) if n.endswith(".mp4") or n.endswith(".part")], os.listdir(d))

    def test_battery_low_while_verify_probe_running(self):
        req, pid = self.slow_verify_probe()
        t0 = time.time()
        self.fresh(level=30)                                # ffprobe 还在跑：电量到下限
        self.assert_probe_aborted(req, pid, "battery_low", t0)

    def test_battery_low_while_source_probe_running(self):
        # 原片探测（经 HTTP 读原片可能卡住）也一样：ffprobe 还没返回就按 battery_low 中止，不等 600 秒、不报 ffmpeg_failed
        req, pid = self.slow_verify_probe("--sleep-source")
        t0 = time.time()
        self.fresh(level=30)
        self.assert_probe_aborted(req, pid, "battery_low", t0)
        self.assertEqual(self.env.ffmpeg_calls(), [], "还没开始编码")

    def test_stale_while_source_probe_running(self):
        req, pid = self.slow_verify_probe("--sleep-source")
        t0 = time.time()
        self.worker.clock = lambda: time.monotonic() + 1000
        self.assert_probe_aborted(req, pid, "device_stale", t0)

    def test_stale_while_verify_probe_running(self):
        req, pid = self.slow_verify_probe()
        t0 = time.time()
        self.worker.clock = lambda: time.monotonic() + 1000  # ffprobe 还在跑：读数过了截止点
        self.assert_probe_aborted(req, pid, "device_stale", t0)


class PostEncodeUpload(unittest.TestCase):
    """上传阶段（算哈希、传成品）也守住读数过期和电量下限：中止后不再往存储写（存储端丢掉没传完的临时文件）。"""

    def setUp(self):
        self.env = worker_fixture.Env(device=dict(RULES))
        self.w = tow_worker.Worker(self.env.cfg)
        self.t = [1000.0]
        self.w.clock = lambda: self.t[0]
        self.w.push_device(report(collected=WALL, age=0.0))
        self.final = os.path.join(self.env.tmp, "A - 2160p.mp4")
        with open(self.final, "wb") as f:
            f.write(b"x" * 4096)
        self.job = {"id": "pe-1", "state": "verifying", "progress": {}, "updated_at": None}
        self.calls = []

    def tearDown(self):
        self.env.cleanup()

    def upload(self, action, rounds):
        def fake(url, path, sha256=None, timeout=None, check=None, progress=None):
            self.calls.append(url)
            for i in range(rounds):
                action(i)
                time.sleep(0.15)                    # 超过 poll_s（0.1）：下一次 check 会看读数
                check()
            return {"path": "/nas/" + os.path.basename(path), "size_bytes": os.path.getsize(path), "sha256": sha256}
        with mock.patch.object(tow_files, "upload", fake):
            return self.w._upload_outputs(self.job, "http://files.invalid/files/v1/tok/out/", self.final, [])

    def test_stale_during_upload_aborts(self):
        def action(i):
            if i == 2:
                self.t[0] += 100                    # 源端停更：过了截止点
        with self.assertRaises(tow_worker.JobFailure) as cm:
            self.upload(action, 30)
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("device_stale", True))
        self.assertEqual(len(self.calls), 1, "中止不是传输错误，不重传")

    def test_low_battery_during_upload_aborts(self):
        def action(i):
            if i == 2:
                self.w.push_device(report(collected=WALL + 30, age=0.0, level=30))
        with self.assertRaises(tow_worker.JobFailure) as cm:
            self.upload(action, 30)
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("battery_low", True))

    def test_unplugged_during_upload_finishes(self):
        def action(i):
            self.w.push_device(report(collected=WALL + 1 + i, age=0.0, level=50, plugged=()))
        path, sidecars = self.upload(action, 3)
        self.assertEqual((path, sidecars), ("/nas/A - 2160p.mp4", []))

    def test_stale_before_upload_does_not_start_it(self):
        self.t[0] += 100
        with self.assertRaises(tow_worker.JobFailure) as cm:
            self.upload(lambda i: None, 1)
        self.assertEqual(cm.exception.code, "device_stale")
        self.assertEqual(self.calls, [], "算哈希时就发现过期，不开始上传")


if __name__ == "__main__":
    unittest.main()
