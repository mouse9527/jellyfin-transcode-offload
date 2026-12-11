"""worker 运行期行为：温控（降速只上报、过热和硬上限停止，不 SIGSTOP）、看门狗、互斥、亮屏、失败清理、重启、字幕外挂、空间、手动暂停。"""

import copy
import json
import os
import signal
import time
import unittest

import tow_api
import tow_worker
import worker_fixture

TOKEN = "t"


class Harness(unittest.TestCase):
    cfg_over = {}

    def setUp(self):
        self.env = worker_fixture.Env(**self.cfg_over)
        self.start()

    def start(self):
        self.worker, self.srv = tow_worker.start(self.env.cfg, tokens=[TOKEN])
        self.c = tow_api.Client("http://127.0.0.1:%d" % self.srv.server_address[1], TOKEN)

    def stop(self):
        with self.worker.lock:
            self.worker.stopping = True
            for jid in list(self.worker.jobs):
                self.worker.cancel_flags[jid] = True
            self.worker.wake.notify_all()
        self.srv.shutdown()
        self.srv.server_close()

    def tearDown(self):
        self.stop()
        self.env.cleanup()

    def submit(self, name="A (2020)", probe=None, extra_files=(), slow=False, **over):
        name = name + (" slow" if slow else "")
        src = self.env.add_source("Movie/%s/%s.mkv" % (name, name), probe, extra_files)
        req = worker_fixture.hdr_request("j-" + str(abs(hash(name)) % 10 ** 8), src, name + " - 2160p HEVC HDR10", **over)
        status, job = self.c.call("POST", "/v1/jobs", req)
        return status, job, req

    def wait(self, job_id, states=tow_api.TERMINAL_STATES, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.c.get(job_id)
            if job["state"] in states:
                return job
            time.sleep(0.05)
        self.fail("timeout, last=%s" % job)

    def wait_progress(self, job_id, pred, timeout=20):
        deadline = time.time() + timeout
        job = None
        while time.time() < deadline:
            job = self.c.get(job_id)
            if pred(job["progress"]):
                return job
            time.sleep(0.05)
        self.fail("timeout, last=%s" % job)

    def dir_of(self, req):
        return os.path.dirname(req["source"]["path"])


class WorkerBehaviour(Harness):

    # ---------------------------------------------------------- 正常路径

    def test_success_writes_final_and_sidecars(self):
        status, job, req = self.submit(
            probe=worker_fixture.source_probe(subs=[("subrip", "chi", False), ("hdmv_pgs_subtitle", "eng", False)]),
            extra_files=[("A (2020).zh.srt", "1\n00:00:01,000 --> 00:00:02,000\n你好\n")])
        self.assertEqual(status, 202, job)
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done)
        d = self.dir_of(req)
        names = sorted(os.listdir(d))
        self.assertIn("A (2020) - 2160p HEVC HDR10.mp4", names)
        self.assertIn("A (2020) - 2160p HEVC HDR10.chi.srt", names)
        self.assertIn("A (2020) - 2160p HEVC HDR10.zh.srt", names)
        self.assertFalse([n for n in names if n.endswith(".part")], names)
        res = done["result"]
        self.assertEqual({s["origin"] for s in res["sidecars"]}, {"embedded", "external"})
        self.assertEqual(res["skipped_subtitles"], [{"codec": "hdmv_pgs_subtitle", "language": "eng", "reason": "graphic_no_ocr"}])
        self.assertEqual(res["probe"]["video"]["level"], "5.1")
        self.assertTrue(res["probe"]["video"]["hdr10"])
        # 色彩三项只在 worker 本地校验，接口 v1 的 ProbeSummary 不加字段（M-774）
        self.assertFalse({"color_primaries", "color_space", "color_range"} & set(res["probe"]["video"]))
        call = self.env.ffmpeg_calls()[-1]
        self.assertEqual([call[call.index(f) + 1] for f in ("-color_primaries", "-color_trc", "-colorspace")],
                         ["bt2020", "smpte2084", "bt2020nc"])
        log = self.env.awake_log()
        self.assertEqual(log[0], "start")
        self.assertEqual(log[-1], "stop")

    def test_existing_sidecar_is_not_overwritten(self):
        status, job, req = self.submit(probe=worker_fixture.source_probe(subs=[("subrip", "chi", False)]),
                                       extra_files=[("A (2020) - 2160p HEVC HDR10.chi.srt", "manual")])
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done)
        with open(os.path.join(self.dir_of(req), "A (2020) - 2160p HEVC HDR10.chi.srt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "manual")
        self.assertEqual(done["result"]["sidecars"], [])

    # ---------------------------------------------------------- 拒绝

    def test_busy_while_running(self):
        s1, _, r1 = self.submit("B (2020)", slow=True)
        self.assertEqual(s1, 202)
        self.wait(r1["id"], ("running",))
        s2, body, _ = self.submit("C (2020)")
        self.assertEqual(s2, 503, body)
        self.assertEqual(body["error"]["code"], "busy")
        self.assertTrue(body["error"]["retryable"])
        caps = self.c.capabilities()
        self.assertFalse(caps["accepting"])
        self.assertIn("busy", caps["health_reasons"])
        self.c.cancel(r1["id"])

    def test_mobile_mcp_blocks_new_jobs(self):
        self.env.set_ctl(mutex=True)
        status, body, _ = self.submit()
        self.assertEqual(status, 503, body)
        self.assertIn("mobile_mcp_active", body["error"]["message"])

    def test_hot_phone_does_not_start(self):
        self.env.set_ctl(temp_milli=80000)
        status, body, _ = self.submit()
        self.assertEqual(status, 503, body)
        self.assertIn("thermal:80C", self.c.capabilities()["health_reasons"])

    def test_paused_file(self):
        open(os.path.join(self.env.cfg["state_dir"], "paused"), "w").close()
        status, body, _ = self.submit()
        self.assertEqual(status, 503, body)
        self.assertIn("paused", self.c.capabilities()["health_reasons"])

    def test_path_outside_roots(self):
        req = worker_fixture.hdr_request("outside-1", "/etc/passwd", "x")
        status, body = self.c.call("POST", "/v1/jobs", req)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["code"], "path_not_allowed")

    # ---------------------------------------------------------- 运行中停下

    def test_thermal_stop(self):
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        time.sleep(0.3)
        self.env.set_ctl(temp_milli=96000)
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "failed", done)
        self.assertEqual(done["error"]["code"], "thermal")
        self.assertTrue(done["error"]["retryable"])
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".part")])
        self.assertEqual(self.env.awake_log()[-1], "stop")

    def test_thermal_status_critical_stops(self):
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        time.sleep(0.3)
        self.env.set_ctl(thermal_status=4)
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "thermal")

    def test_battery_blocks_new_jobs(self):
        self.env.set_ctl(battery_temp=41.0)
        status, body, _ = self.submit()
        self.assertEqual(status, 503, body)
        self.assertIn("battery:41C", self.c.capabilities()["health_reasons"])

    def test_unreadable_battery_is_unhealthy(self):
        self.env.set_ctl(battery_unreadable=True)
        caps = self.c.capabilities()
        self.assertFalse(caps["healthy"])
        self.assertIn("battery_unreadable", caps["health_reasons"])

    def test_capabilities_report_tools_and_storage(self):
        caps = self.c.capabilities()
        self.assertEqual(caps["ffmpeg_version"], "9.1-fake")
        self.assertEqual(caps["storage"], {"source": ["path"], "output": ["path"]})
        self.assertEqual(caps["device"]["battery_level"], 80)
        self.assertTrue(caps["device"]["charging"])

    def test_mobile_mcp_preempts(self):
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        time.sleep(0.3)
        self.env.set_ctl(mutex=True)
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"]["code"], "preempted")
        self.assertTrue(done["error"]["retryable"])

    def test_cancel_removes_part(self):
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        job = self.c.cancel(req["id"])
        self.assertEqual(job["state"], "cancelled")
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".part")])

    # ---------------------------------------------------------- 失败

    def test_ffmpeg_failure(self):
        self.env.set_ctl(exit=1)
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "ffmpeg_failed")
        self.assertIn("fake encoder failure", done["error"]["message"])
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".part") or n.endswith(".mp4")])

    def test_verify_failure(self):
        self.env.set_ctl(level_override=183)
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "verify_failed")
        self.assertIn("level 6.1", done["error"]["message"])
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".mp4") or n.endswith(".part")])

    def test_color_tags_wrong_fails_with_color_code(self):
        # M-775：编码器没按参数写色彩标记（矩阵 GBR），码流过滤器也没生效 → 校验不过，错误码能看出原因，可重试，不留成品
        self.env.set_ctl(color_override={"color_space": "gbr"}, bsf_noop=True)
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"]["code"], "verify_color_gbr")
        self.assertTrue(done["error"]["retryable"])
        self.assertIn("GBR", done["error"]["message"])
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".mp4") or n.endswith(".part")])

    def test_color_primaries_unknown_fails_with_own_code(self):
        # 审查 R1：原色 unknown 和矩阵 GBR 上报的错误码要能区分（GitHub #12）
        self.env.set_ctl(color_override={"color_primaries": "unknown"}, bsf_noop=True)
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"]["code"], "verify_color_unknown")
        self.assertNotEqual(done["error"]["code"], "verify_color_gbr")
        self.assertTrue(done["error"]["retryable"])
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".mp4") or n.endswith(".part")])

    def test_color_primaries_missing_fails_with_unknown_code(self):
        self.env.set_ctl(color_override={"color_primaries": None}, bsf_noop=True)
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "verify_color_unknown")

    def test_sdr_tagged_smpte2084_fails(self):
        # E08、E09：SDR 目标的成品被标成 smpte2084，hevc_metadata 也没改过来 → verify_output 兜底
        self.env.set_ctl(color_override={"color_transfer": "smpte2084"}, bsf_noop=True)
        target = copy.deepcopy(worker_fixture.hdr_request("x", "/x", "x")["target"])
        target["video"].update(dynamic_range="sdr", profile="main", level="4.1", max_width=1920, max_height=1080,
                               bitrate_kbps=10000)
        _, _, req = self.submit(probe=worker_fixture.source_probe(width=1920, height=800, transfer="bt709"), target=target)
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "verify_color_mismatch")
        self.assertIn("smpte2084", done["error"]["message"])

    def sdr_target(self):
        target = copy.deepcopy(worker_fixture.hdr_request("x", "/x", "x")["target"])
        target["video"].update(dynamic_range="sdr", profile="main10", level="4.1", max_width=1920, max_height=1080,
                               bitrate_kbps=10000)
        return target

    def test_sdr_encoder_ignores_color_trc_bsf_fixes_vui(self):
        # M-777：c2.qti.hevc.encoder 在 main10 SDR 下随机忽略 -color_trc、把 VUI 写成 smpte2084；
        # hevc_metadata 同一趟改写成 bt709，成品校验通过，不用重试
        self.env.set_ctl(color_override={"color_transfer": "smpte2084"})
        _, _, req = self.submit(probe=worker_fixture.source_probe(width=1920, height=800, transfer="bt709"),
                                target=self.sdr_target())
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done.get("error"))
        self.assertEqual(len(self.env.ffmpeg_calls()), 1)
        args = self.env.ffmpeg_calls()[-1]
        self.assertEqual(args[args.index("-bsf:v") + 1], tow_worker.HEVC_METADATA_BSF["sdr"])
        self.assertEqual(args[args.index("-color_trc") + 1], "bt709")
        self.assertIn("A (2020) - 2160p HEVC HDR10.mp4", os.listdir(self.dir_of(req)))

    def test_hdr10_encoder_writes_default_tags_bsf_fixes_vui(self):
        # 编码器完全不按参数写（原色 unknown / smpte170m / GBR）时，HDR10 成品也由 hevc_metadata 改对
        self.env.set_ctl(color_override={"color_primaries": "unknown", "color_transfer": "smpte170m",
                                         "color_space": "gbr"})
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done.get("error"))
        self.assertTrue(done["result"]["probe"]["video"]["hdr10"])
        args = self.env.ffmpeg_calls()[-1]
        self.assertEqual(args[args.index("-bsf:v") + 1], tow_worker.HEVC_METADATA_BSF["hdr10"])

    def test_sdr_job_passes_bt709_tags(self):
        target = copy.deepcopy(worker_fixture.hdr_request("x", "/x", "x")["target"])
        target["video"].update(dynamic_range="sdr", profile="main", level="4.1", max_width=1920, max_height=1080,
                               bitrate_kbps=10000)
        _, _, req = self.submit(probe=worker_fixture.source_probe(width=1920, height=800, transfer="bt709"), target=target)
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done.get("error"))
        args = self.env.ffmpeg_calls()[-1]
        for name, value in (("-color_primaries", "bt709"), ("-color_trc", "bt709"), ("-colorspace", "bt709"),
                            ("-color_range", "tv")):
            self.assertEqual(args[args.index(name) + 1], value)

    def test_output_exists(self):
        _, _, req = self.submit(extra_files=[("A (2020) - 2160p HEVC HDR10.mp4", "x")])
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "output_exists")
        self.assertFalse(done["error"]["retryable"])

    def test_part_in_use_and_stale(self):
        _, _, req = self.submit(extra_files=[("A (2020) - 2160p HEVC HDR10.mp4.part", "x")])
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "output_busy")
        # 另一个任务正在写的 .part 不能被这个任务删掉
        self.assertTrue(os.path.exists(os.path.join(self.dir_of(req), "A (2020) - 2160p HEVC HDR10.mp4.part")))
        part = os.path.join(self.dir_of(req), "A (2020) - 2160p HEVC HDR10.mp4.part")
        old = time.time() - 3 * 3600
        os.utime(part, (old, old))
        req2 = dict(req, id=req["id"] + "-2")
        status, _ = self.c.call("POST", "/v1/jobs", req2)
        self.assertEqual(status, 202)
        self.assertEqual(self.wait(req2["id"])["state"], "succeeded")

    def test_source_changed(self):
        name = "D (2020)"
        src = self.env.add_source("Movie/%s/%s.mkv" % (name, name))
        req = worker_fixture.hdr_request("sz-1", src, name + " - x")
        req["source"]["size_bytes"] = 1
        self.assertEqual(self.c.call("POST", "/v1/jobs", req)[0], 202)
        self.assertEqual(self.wait("sz-1")["error"]["code"], "source_changed")

    def test_unsupported_source(self):
        _, _, req = self.submit(probe=worker_fixture.source_probe(transfer="bt709"))
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "unsupported_source")
        self.assertFalse(done["error"]["retryable"])

    # ---------------------------------------------------------- 重启

    def test_restart_marks_running_job_and_cleans_part(self):
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        part = os.path.join(self.dir_of(req), "A (2020) slow - 2160p HEVC HDR10.mp4.part")
        # 任务先进 running 再占 .part、记进状态文件：等两件事都发生了再「杀进程」
        state_file = os.path.join(self.env.cfg["state_dir"], "jobs.json")
        saved = None
        deadline = time.time() + 10
        while time.time() < deadline:
            if os.path.exists(part):
                with open(state_file, encoding="utf-8") as f:
                    saved = json.load(f)
                if part in saved.get("parts", {}).get(req["id"], []):
                    break
            time.sleep(0.05)
        self.assertTrue(os.path.exists(part))
        self.assertIn(part, saved["parts"][req["id"]])
        # 模拟进程被杀：不走正常的取消，直接丢掉对象、用同一个 state_dir 重新起
        old = self.worker
        self.stop()
        deadline = time.time() + 20
        while old.current and time.time() < deadline:  # 等旧的执行线程收尾，免得它晚一步覆盖状态文件
            time.sleep(0.05)
        self.assertIsNone(old.current)
        os.makedirs(self.env.cfg["state_dir"], exist_ok=True)
        with open(os.path.join(self.env.cfg["state_dir"], "jobs.json"), "w", encoding="utf-8") as f:
            json.dump(saved, f)
        with open(part, "w") as f:
            f.write("half")
        self.start()
        job = self.c.get(req["id"])
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["error"]["code"], "worker_restarted")
        self.assertTrue(job["error"]["retryable"])
        self.assertFalse(os.path.exists(part))


class Fencing(Harness):
    def test_cancel_of_unknown_id_fences_it_across_restart(self):
        # DELETE 一个还没有的 id：封住它（写进状态文件）再回 404 fenced，之后（包括重启后）同 id 的提交 409、不入队
        name = "Fence (2020)"
        src = self.env.add_source("Movie/%s/%s.mkv" % (name, name))
        req = worker_fixture.hdr_request("fence-1.d1", src, name + " - 2160p HEVC HDR10")
        status, body = self.c.call("DELETE", "/v1/jobs/fence-1.d1")
        self.assertEqual((status, body["error"]["code"]), (404, "fenced"))
        with open(os.path.join(self.env.cfg["state_dir"], "jobs.json"), encoding="utf-8") as f:
            self.assertIn("fence-1.d1", json.load(f)["fenced"])
        self.stop()
        self.start()
        status, body = self.c.call("POST", "/v1/jobs", req)
        self.assertEqual((status, body["error"]["code"]), (409, "id_conflict"))
        self.assertEqual(self.c.call("GET", "/v1/jobs/fence-1.d1")[0], 404)
        self.assertNotIn("fence-1.d1", self.worker.jobs)


class _SignalLog:
    """记下 worker 发给 ffmpeg 进程组的信号（worker 在本进程里跑）。"""

    def __enter__(self):
        self.sent = []
        self.orig = tow_worker._signal_group

        def rec(proc, sig):
            self.sent.append(sig)
            return self.orig(proc, sig)

        tow_worker._signal_group = rec
        return self

    def __exit__(self, *_exc):
        tow_worker._signal_group = self.orig


class ExtraBsfKept(Harness):
    """审查 R1：encoders.hevc.extra_args 已配视频码流过滤器时，色彩改写接在它后面，两者同一趟都生效。"""
    cfg_over = {"encoders": {"hevc": {"extra_args": ["-bsf:v", "hevc_metadata=level=150"]}}}

    def test_extra_level_bsf_and_color_bsf_both_apply(self):
        # 编码器按 -level:v 写 5.1（153）、并忽略 -color_trc 写成 smpte2084；
        # 已配的 level=150 和 M-777 的色彩改写都生效：成品 level 5、传递特性 bt709，一次成功
        self.env.set_ctl(color_override={"color_transfer": "smpte2084"})
        target = copy.deepcopy(worker_fixture.hdr_request("x", "/x", "x")["target"])
        target["video"].update(dynamic_range="sdr", profile="main10", level="5.1", max_width=1920, max_height=1080,
                               bitrate_kbps=10000)
        _, _, req = self.submit(probe=worker_fixture.source_probe(width=1920, height=800, transfer="bt709"),
                                target=target)
        done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done.get("error"))
        self.assertEqual(len(self.env.ffmpeg_calls()), 1)
        self.assertEqual(done["result"]["probe"]["video"]["level"], "5")
        args = self.env.ffmpeg_calls()[-1]
        self.assertEqual(args.count("-bsf:v"), 1)
        self.assertEqual(args[args.index("-bsf:v") + 1], "hevc_metadata=level=150," + tow_worker.HEVC_METADATA_BSF["sdr"])


class HotStops(Harness):
    """过热不再 SIGSTOP 暂停 ffmpeg（M-736：MediaCodec 被暂停 / 继续十来次后卡死），持续 hot_confirm_s 就停止、交回重排。"""
    cfg_over = {"throttle": {"hot_confirm_s": 0.5}, "cpu": {"threads": 4}}

    def test_hot_battery_stops_job_without_sigstop(self):
        with _SignalLog() as sig:
            self.env.set_ctl(slow_seconds=30)
            _, _, req = self.submit(slow=True)
            self.wait(req["id"], ("running",))
            self.env.set_ctl(slow_seconds=30, battery_temp=44.0)
            job = self.wait_progress(req["id"], lambda p: p.get("throttle") == "reduced")
            self.assertEqual(job["state"], "running")
            self.assertNotIn("paused_s", job["progress"])
            done = self.wait(req["id"])
        self.assertEqual((done["state"], done["error"]["code"], done["error"]["retryable"]), ("failed", "thermal", True), done)
        self.assertIn("电池 44.0°C", done["error"]["message"])
        self.assertNotIn(signal.SIGSTOP, sig.sent, "温控不能暂停 ffmpeg")
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".part")])
        self.assertEqual(self.env.awake_log()[-1], "stop")
        self.assertEqual(self.c.capabilities()["device"]["throttle"], "none")
        self.assertIn("battery:44C", self.c.capabilities()["health_reasons"], "凉下来之前不接新任务")

    def test_short_hot_spike_does_not_stop(self):
        with _SignalLog() as sig:
            self.env.set_ctl(slow_seconds=2)
            _, _, req = self.submit(slow=True)
            self.wait(req["id"], ("running",))
            self.env.set_ctl(slow_seconds=2, battery_temp=44.0)
            self.wait_progress(req["id"], lambda p: p.get("throttle") == "reduced")
            self.env.set_ctl(slow_seconds=2, battery_temp=36.0)     # 不到 hot_confirm_s 就降下来
            done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done)
        self.assertNotIn(signal.SIGSTOP, sig.sent)

    def test_retry_after_thermal_stop_halves_decode_threads(self):
        self.env.set_ctl(slow_seconds=30)
        _, _, req = self.submit(slow=True)
        self.wait(req["id"], ("running",))
        self.env.set_ctl(slow_seconds=30, battery_temp=44.0)
        self.assertEqual(self.wait(req["id"])["error"]["code"], "thermal")
        # 调度服务重排后再派过来：新的 worker 任务 id，同一部片
        self.env.set_ctl(slow_seconds=0.5)
        again = worker_fixture.hdr_request("j-retry-1", req["source"]["path"], req["output"]["basename"])
        status, body = self.c.call("POST", "/v1/jobs", again)
        self.assertEqual(status, 202, body)
        self.assertEqual(self.wait(again["id"])["state"], "succeeded")
        threads = [c[c.index("-threads") + 1] for c in self.env.ffmpeg_calls() if "-threads" in c and "-i" in c]
        self.assertEqual(threads, ["4", "2"], "第一次按配置 4 线程，过热停过一次后减半")


class Reduced(Harness):
    def test_warm_battery_only_reports_and_finishes(self):
        # 开跑前电池 41°C 不接任务；先凉着提交，跑起来后再升温：只报 reduced，不动 ffmpeg，照常跑完
        with _SignalLog() as sig:
            self.env.set_ctl(slow_seconds=1.5)
            _, _, req = self.submit(slow=True)
            self.wait(req["id"], ("running",))
            self.env.set_ctl(slow_seconds=1.5, battery_temp=41.0)
            self.wait_progress(req["id"], lambda p: p.get("throttle") == "reduced")
            done = self.wait(req["id"])
        self.assertEqual(done["state"], "succeeded", done)
        self.assertEqual(sig.sent, [], "降速档不发任何信号")


class Watchdog(Harness):
    """ffmpeg 卡死（进度不动、成品不再写）：stall_s 秒后停止任务，stalled（可重试），并报原因。"""
    cfg_over = {"watchdog": {"stall_s": 0.8}}

    def test_stalled_ffmpeg_is_stopped_and_reported(self):
        self.env.set_ctl(slow_seconds=30, stall_after_s=0.4)
        _, _, req = self.submit(slow=True)
        t0 = time.time()
        done = self.wait(req["id"])
        self.assertEqual((done["state"], done["error"]["code"], done["error"]["retryable"]), ("failed", "stalled", True), done)
        self.assertIn("判定卡死", done["error"]["message"])
        self.assertLess(time.time() - t0, 15)
        self.assertFalse([n for n in os.listdir(self.dir_of(req)) if n.endswith(".part")])
        self.assertEqual(self.env.awake_log()[-1], "stop")

    def test_slow_but_moving_job_is_not_stopped(self):
        self.env.set_ctl(slow_seconds=2)              # 进度一直在动，总时长超过 stall_s
        _, _, req = self.submit(slow=True)
        self.assertEqual(self.wait(req["id"])["state"], "succeeded")


class MissingEncoder(Harness):
    def test_missing_mediacodec_is_unhealthy(self):
        self.stop()
        self.env.set_ctl(no_mediacodec=True)
        self.start()
        caps = self.c.capabilities()
        self.assertFalse(caps["healthy"])
        self.assertIn("encoder_missing:hevc_mediacodec", caps["health_reasons"])


class NoSpace(Harness):
    cfg_over = {"space_margin_bytes": 10 ** 18}

    def test_no_space(self):
        _, _, req = self.submit()
        done = self.wait(req["id"])
        self.assertEqual(done["error"]["code"], "no_space")
        self.assertTrue(done["error"]["retryable"])


if __name__ == "__main__":
    unittest.main()
