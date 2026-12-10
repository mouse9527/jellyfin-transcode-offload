"""接口 v1 的契约测试：任何实现（假后端、手机 worker、调度服务）都跑同一套。

用法：写一个 unittest.TestCase 子类，同时继承 ContractSuite，在 setUp 里起好服务并设置
    self.base_url、self.token
再实现
    make_request(job_id, slow=False) -> dict   对这个实现合法的请求；slow=True 时任务要跑得足够久，能被取消
可选覆盖
    happy_timeout（秒）、beyond_caps(request)（把请求改成 schema 合法但超出能力）
    admin_token：实现有管理接口（drain，目前只有调度服务）时设置，跑「管理接口」那一组；不设置就跳过那一组
"""

import copy
import json
import time
import urllib.error
import urllib.request
import uuid

import tow_api


class ContractSuite:
    happy_timeout = 30.0
    schema = None
    admin_token = None

    # ------------------------------------------------------------ 工具

    @classmethod
    def _schema(cls):
        if ContractSuite.schema is None:
            ContractSuite.schema = tow_api.Schema()
        return ContractSuite.schema

    def client(self, token=None):
        return tow_api.Client(self.base_url, self.token if token is None else token, timeout=10)

    def new_id(self, tag="c"):
        return "%s-%s" % (tag, uuid.uuid4().hex[:12])

    def assertSchema(self, value, name):
        errs = self._schema().validate(value, name)
        self.assertEqual(errs, [], "%s 不符合 schema：%s\n%s" % (name, errs, json.dumps(value, ensure_ascii=False)[:2000]))

    def assertError(self, status, body, want_status, want_code=None):
        self.assertEqual(status, want_status, body)
        self.assertSchema(body, "Error")
        if want_code:
            self.assertEqual(body["error"]["code"], want_code, body)

    def wait_state(self, job_id, states, timeout=None):
        deadline = time.time() + (timeout or self.happy_timeout)
        last = None
        while time.time() < deadline:
            status, last = self.client().call("GET", "/v1/jobs/" + job_id)
            self.assertEqual(status, 200, last)
            if last["state"] in states:
                return last
            time.sleep(0.1)
        self.fail("任务 %s 在 %ss 内没有到 %s，最后状态 %s" % (job_id, timeout or self.happy_timeout, states, last and last["state"]))

    def beyond_caps(self, req):
        req["target"]["video"]["level"] = "6.2"
        return req

    # ------------------------------------------------------------ 鉴权

    def test_auth_required_everywhere(self):
        req = self.make_request(self.new_id())
        for token in ("", "wrong-token"):
            c = self.client(token=token) if token else None
            for method, path, body in (("GET", "/v1/capabilities", None),
                                       ("POST", "/v1/jobs", req),
                                       ("GET", "/v1/jobs/x1", None),
                                       ("DELETE", "/v1/jobs/x1", None)):
                if c is None:
                    status, data = _call_without_auth(self.base_url, method, path, body)
                else:
                    status, data = c.call(method, path, body)
                self.assertError(status, data, 401, "unauthorized")
        # 未授权的提交不能留下任务
        status, data = self.client().call("GET", "/v1/jobs/" + req["id"])
        self.assertError(status, data, 404, "not_found")

    # ------------------------------------------------------------ 能力

    def test_capabilities_schema(self):
        status, caps = self.client().call("GET", "/v1/capabilities")
        self.assertEqual(status, 200, caps)
        self.assertSchema(caps, "Capabilities")
        self.assertEqual(caps["api_version"], "1")

    # ------------------------------------------------------------ 提交与幂等

    def test_submit_then_get(self):
        req = self.make_request(self.new_id())
        status, job = self.client().call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, job)
        self.assertSchema(job, "Job")
        self.assertEqual(job["id"], req["id"])
        self.assertTrue(tow_api.same_request(job["request"], req), "Job.request 要原样回显请求")
        status, got = self.client().call("GET", "/v1/jobs/" + req["id"])
        self.assertEqual(status, 200, got)
        self.assertSchema(got, "Job")
        self.assertEqual(got["id"], req["id"])

    def test_submit_is_idempotent(self):
        req = self.make_request(self.new_id())
        s1, j1 = self.client().call("POST", "/v1/jobs", req)
        self.assertEqual(s1, 202, j1)
        s2, j2 = self.client().call("POST", "/v1/jobs", copy.deepcopy(req))
        self.assertEqual(s2, 200, j2)
        self.assertSchema(j2, "Job")
        self.assertEqual(j2["id"], j1["id"])
        self.assertEqual(j2["created_at"], j1["created_at"])

    def test_same_id_different_request_conflicts(self):
        req = self.make_request(self.new_id())
        s1, j1 = self.client().call("POST", "/v1/jobs", req)
        self.assertEqual(s1, 202, j1)
        other = copy.deepcopy(req)
        other["target"]["video"]["bitrate_kbps"] = req["target"]["video"]["bitrate_kbps"] - 1
        s2, body = self.client().call("POST", "/v1/jobs", other)
        self.assertError(s2, body, 409, "id_conflict")

    # ------------------------------------------------------------ 拒绝不合法的请求

    def test_rejects_ffmpeg_arguments(self):
        req = self.make_request(self.new_id())
        req["target"]["video"]["ffmpeg_args"] = ["-c:v", "libx265"]
        status, body = self.client().call("POST", "/v1/jobs", req)
        self.assertError(status, body, 400, "bad_request")
        req = self.make_request(self.new_id())
        req["ffmpeg"] = "-vf scale=1:1"
        status, body = self.client().call("POST", "/v1/jobs", req)
        self.assertError(status, body, 400, "bad_request")

    def test_rejects_invalid_requests(self):
        bad = []
        r = self.make_request(self.new_id()); del r["target"]; bad.append(r)
        r = self.make_request(self.new_id()); r["source"]["path"] = "relative/x.mkv"; bad.append(r)
        r = self.make_request(self.new_id()); r["output"]["basename"] = "../escape"; bad.append(r)
        r = self.make_request(self.new_id()); r["target"]["video"]["codec"] = "av1"; bad.append(r)
        r = self.make_request(self.new_id()); r["target"]["video"]["bitrate_kbps"] = "35M"; bad.append(r)
        r = self.make_request(self.new_id()); r["id"] = "-bad id"; bad.append(r)
        for req in bad:
            status, body = self.client().call("POST", "/v1/jobs", req)
            self.assertError(status, body, 400, "bad_request")

    def test_rejects_ambiguous_storage(self):
        # 原片 path 和 uri 只能给一个；输出 directory 和 upload 只能给一个
        r = self.make_request(self.new_id())
        r["source"]["uri"] = "https://files.example/files/v1/abcdefabcdefabcdef/source"
        if "path" not in r["source"]:
            r["source"]["path"] = "/media/x.mkv"
        status, body = self.client().call("POST", "/v1/jobs", r)
        self.assertError(status, body, 400, "bad_request")
        r = self.make_request(self.new_id())
        r["output"]["directory"] = "/media/out"
        r["output"]["upload"] = {"url": "https://files.example/files/v1/abcdefabcdefabcdef/out/"}
        status, body = self.client().call("POST", "/v1/jobs", r)
        self.assertError(status, body, 400, "bad_request")

    def test_rejects_malformed_json(self):
        status, body = _raw(self.base_url, "POST", "/v1/jobs", b"{not json", self.token)
        self.assertError(status, body, 400, "bad_request")

    def test_target_beyond_capabilities(self):
        req = self.beyond_caps(self.make_request(self.new_id()))
        self.assertSchema(req, "JobRequest")
        status, body = self.client().call("POST", "/v1/jobs", req)
        self.assertError(status, body, 422, "unsupported_target")

    # ------------------------------------------------------------ 查询 / 取消不存在的任务

    def test_unknown_job(self):
        # GET 没有的任务：404 not_found；DELETE 没有的任务：封住 id 后回 404 fenced（见下一条）
        for method, code in (("GET", "not_found"), ("DELETE", "fenced")):
            status, body = self.client().call(method, "/v1/jobs/no-such-job-" + uuid.uuid4().hex[:6])
            self.assertError(status, body, 404, code)

    def test_cancel_of_unknown_id_fences_it(self):
        # DELETE 一个还没有的 id：回 404 fenced（明确的封号确认），并且这个 id 之后不能再提交（409）。
        # 调用方只凭 fenced 确认「还在路上的旧提交」不会在它确认之后再入队；普通 404 not_found 不算
        req = self.make_request(self.new_id())
        status, body = self.client().call("DELETE", "/v1/jobs/" + req["id"])
        self.assertError(status, body, 404, "fenced")
        status, body = self.client().call("DELETE", "/v1/jobs/" + req["id"])
        self.assertError(status, body, 404, "fenced")         # 重复 DELETE 幂等
        status, body = self.client().call("POST", "/v1/jobs", req)
        self.assertError(status, body, 409, "id_conflict")
        status, body = self.client().call("GET", "/v1/jobs/" + req["id"])
        self.assertError(status, body, 404, "not_found")

    # ------------------------------------------------------------ 跑完 / 取消

    def test_job_runs_to_success(self):
        req = self.make_request(self.new_id())
        status, job = self.client().call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, job)
        done = self.wait_state(req["id"], tow_api.TERMINAL_STATES)
        self.assertSchema(done, "Job")
        self.assertEqual(done["state"], "succeeded", done)
        self.assertIsNone(done["error"])
        result = done["result"]
        self.assertIsNotNone(result)
        self.assertTrue(result["path"].endswith("/" + req["output"]["basename"] + ".mp4"), result["path"])
        self.assertIsNotNone(done["finished_at"])

    def test_cancel(self):
        req = self.make_request(self.new_id(), slow=True)
        status, job = self.client().call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, job)
        status, cancelled = self.client().call("DELETE", "/v1/jobs/" + req["id"])
        self.assertEqual(status, 200, cancelled)
        self.assertSchema(cancelled, "Job")
        final = self.wait_state(req["id"], tow_api.TERMINAL_STATES)
        self.assertEqual(final["state"], "cancelled", final)
        # 取消是幂等的
        status, again = self.client().call("DELETE", "/v1/jobs/" + req["id"])
        self.assertEqual(status, 200, again)
        self.assertEqual(again["state"], "cancelled")

    # ------------------------------------------------------------ 管理接口：drain（暂停接单）

    def _need_admin(self):
        if not self.admin_token:
            self.skipTest("这个实现没有管理接口")
        self.addCleanup(self._undrain_quietly)

    def _undrain_quietly(self):
        # addCleanup 在 tearDown 之后跑，服务可能已经停了
        try:
            self.client(token=self.admin_token).call("DELETE", "/v1/admin/drain")
        except OSError:
            pass

    def drain_status(self):
        status, body = self.client(token=self.admin_token).call("GET", "/v1/admin/drain")
        self.assertEqual(status, 200, body)
        self.assertSchema(body, "DrainStatus")
        return body

    def wait_drain(self, pred, timeout=None):
        deadline = time.time() + (timeout or self.happy_timeout)
        st = None
        while time.time() < deadline:
            st = self.drain_status()
            if pred(st):
                return st
            time.sleep(0.1)
        self.fail("drain 状态在时限内没有到预期，最后：%s" % st)

    def test_admin_needs_admin_token(self):
        self._need_admin()
        for method in ("GET", "POST", "DELETE"):
            status, body = _call_without_auth(self.base_url, method, "/v1/admin/drain", None)
            self.assertError(status, body, 401, "unauthorized")
            status, body = self.client(token="wrong-token").call(method, "/v1/admin/drain")
            self.assertError(status, body, 401, "unauthorized")
            # 调用方（Jellyfin 插件）的令牌不能切 drain
            status, body = self.client().call(method, "/v1/admin/drain", {} if method == "POST" else None)
            self.assertError(status, body, 403, "forbidden")
        self.assertFalse(self.drain_status()["draining"])
        # 管理令牌也不能当调用方令牌用
        admin = self.client(token=self.admin_token)
        req = self.make_request(self.new_id())
        for method, path, body in (("GET", "/v1/capabilities", None), ("POST", "/v1/jobs", req),
                                   ("GET", "/v1/jobs/" + req["id"], None), ("DELETE", "/v1/jobs/" + req["id"], None)):
            status, data = admin.call(method, path, body)
            self.assertError(status, data, 403, "forbidden")
        status, data = self.client().call("GET", "/v1/jobs/" + req["id"])
        self.assertError(status, data, 404, "not_found")

    def test_drain_rejects_new_jobs_then_resumes(self):
        self._need_admin()
        admin = self.client(token=self.admin_token)
        before = self.make_request(self.new_id())
        status, job = self.client().call("POST", "/v1/jobs", before)
        self.assertEqual(status, 202, job)

        status, st = admin.call("POST", "/v1/admin/drain", {"reason": "contract"})
        self.assertEqual(status, 200, st)
        self.assertSchema(st, "DrainStatus")
        self.assertTrue(st["draining"])
        self.assertEqual(st["reason"], "contract")
        # 幂等：再开一次不改起始时间和原因
        status, again = admin.call("POST", "/v1/admin/drain", {"reason": "other"})
        self.assertEqual(status, 200, again)
        self.assertEqual((again["since"], again["reason"]), (st["since"], "contract"))

        new = self.make_request(self.new_id())
        status, body = self.client().call("POST", "/v1/jobs", new)
        self.assertError(status, body, 503, "draining")
        self.assertTrue(body["error"]["retryable"], "draining 要能按稍后重试处理")
        status, body = self.client().call("GET", "/v1/jobs/" + new["id"])
        self.assertError(status, body, 404, "not_found")
        # 已有任务的幂等重交不受影响
        status, same = self.client().call("POST", "/v1/jobs", copy.deepcopy(before))
        self.assertEqual(status, 200, same)
        status, caps = self.client().call("GET", "/v1/capabilities")
        self.assertEqual(status, 200, caps)
        self.assertSchema(caps, "Capabilities")
        self.assertFalse(caps["accepting"])
        self.assertIn("draining", caps["health_reasons"])

        status, st = admin.call("DELETE", "/v1/admin/drain")
        self.assertEqual(status, 200, st)
        self.assertSchema(st, "DrainStatus")
        self.assertFalse(st["draining"])
        self.assertIsNone(st["since"])
        status, again = admin.call("DELETE", "/v1/admin/drain")
        self.assertEqual(status, 200, again)
        status, job = self.client().call("POST", "/v1/jobs", new)
        self.assertEqual(status, 202, job)

    def test_drain_status_reports_running_job_until_it_ends(self):
        self._need_admin()
        req = self.make_request(self.new_id(), slow=True)
        status, job = self.client().call("POST", "/v1/jobs", req)
        self.assertEqual(status, 202, job)
        self.wait_state(req["id"], ("running", "verifying"))
        status, st = self.client(token=self.admin_token).call("POST", "/v1/admin/drain", {})
        self.assertEqual(status, 200, st)
        self.assertFalse(st["idle"], st)
        self.assertFalse(st["drained"], st)
        self.assertGreaterEqual(st["running"], 1)
        self.assertIn(req["id"], [j["id"] for j in st["active_jobs"]])
        status, _ = self.client().call("DELETE", "/v1/jobs/" + req["id"])
        self.assertEqual(status, 200)
        st = self.wait_drain(lambda s: s["idle"])
        self.assertTrue(st["drained"], st)
        self.assertEqual(st["running"], 0)


def _raw(base_url, method, path, data, token=None):
    req = urllib.request.Request(base_url.rstrip("/") + path, data=data, method=method)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _call_without_auth(base_url, method, path, body):
    data = None if body is None else json.dumps(body).encode("utf-8")
    return _raw(base_url, method, path, data, None)
