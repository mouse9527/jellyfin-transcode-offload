"""接口定义本身：引用都能解析、示例符合 schema、校验器能挡住典型错误。"""

import glob
import json
import os
import unittest

import tow_api

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
EXAMPLES = os.path.join(ROOT, "api", "examples")
HTTP_METHODS = ("get", "post", "put", "patch", "delete")


def _refs(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "$ref":
                yield v
            else:
                yield from _refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from _refs(v)


class OpenApiDocument(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = tow_api.Schema(os.path.join(ROOT, "api", "openapi.json"))

    def test_version_and_paths(self):
        doc = self.schema.doc
        self.assertEqual(doc["openapi"], "3.1.0")
        self.assertEqual(sorted(doc["paths"]), ["/v1/admin/drain", "/v1/admin/holds", "/v1/admin/holds/{id}", "/v1/admin/workers",
                                                "/v1/admin/workers/{name}/push", "/v1/capabilities", "/v1/device", "/v1/jobs",
                                                "/v1/jobs/{id}"])
        self.assertEqual(sorted(doc["paths"]["/v1/jobs/{id}"]), ["delete", "get", "parameters"])
        self.assertEqual(sorted(k for k in doc["paths"]["/v1/admin/drain"] if k in HTTP_METHODS), ["delete", "get", "post"])
        self.assertEqual(doc["security"], [{"bearer": []}])

    def test_all_refs_resolve(self):
        refs = set(_refs(self.schema.doc))
        self.assertTrue(refs)
        for ref in refs:
            self.schema._resolve(ref)

    def test_every_operation_declares_401(self):
        for path, ops in self.schema.doc["paths"].items():
            for method, op in ops.items():
                if method not in HTTP_METHODS:
                    continue
                self.assertIn("401", op["responses"], "%s %s" % (method, path))

    def test_admin_operations_declare_403_and_404(self):
        for path, ops in self.schema.doc["paths"].items():
            if not path.startswith("/v1/admin/"):
                continue
            for method, op in ops.items():
                if method in HTTP_METHODS:
                    self.assertIn("403", op["responses"], (path, method))
                    self.assertIn("404", op["responses"], (path, method))

    def test_unattended_schemas(self):
        """M-747：读数推送、挂起。挂起的任务对外仍是 queued（v1 状态枚举不变），另带可选的 hold。"""
        s = self.schema
        self.assertEqual(s.doc["components"]["schemas"]["Job"]["properties"]["state"]["enum"],
                         ["queued", "running", "verifying", "succeeded", "failed", "cancelled"])
        self.assertNotIn("hold", s.doc["components"]["schemas"]["Job"]["required"])
        rep = {"collected_at": "2026-12-10T08:00:00.123Z", "age_s": 4.5, "battery_temp_c": 33.5, "battery_level": 78,
               "charging": False, "plugged": ["usb"], "cpu_temp_c": 52.1, "thermal_status": 0}
        self.assertEqual(s.validate(rep, "DeviceReport"), [])
        self.assertEqual(s.validate(dict(rep, plugged=None, battery_level=None), "DeviceReport"), [])
        self.assertTrue(s.validate(dict(rep, plugged=["usb", "magic"]), "DeviceReport"))
        self.assertTrue(s.validate(dict(rep, collected_at="2026-12-10T08:00:00+08:00"), "DeviceReport"))
        self.assertTrue(s.validate(dict(rep, age_s=-1), "DeviceReport"))
        bad = dict(rep)
        del bad["plugged"]
        self.assertTrue(s.validate(bad, "DeviceReport"))
        hold = {"reason": "battery_low", "since": "2026-12-10T08:00:00Z", "stops": 2}
        self.assertEqual(s.validate(hold, "Hold"), [])
        self.assertTrue(s.validate(dict(hold, stops=0), "Hold"))
        with open(os.path.join(EXAMPLES, "job-failed.json"), encoding="utf-8") as f:
            job = json.load(f)
        queued = dict(job, state="queued", finished_at=None, hold=hold)
        self.assertEqual(s.validate(queued, "Job"), [])
        self.assertTrue(s.validate(dict(queued, state="held"), "Job"), "不新增任务状态")
        code_doc = s.doc["components"]["schemas"]["ErrorBody"]["properties"]["code"]["description"]
        for code in ("battery_low", "device_stale"):
            self.assertIn(code, code_doc)

    def test_draining_is_documented_and_retryable(self):
        submit = self.schema.doc["paths"]["/v1/jobs"]["post"]["responses"]
        self.assertIn("draining", submit["503"]["description"])
        self.assertIn("403", submit)
        code_doc = self.schema.doc["components"]["schemas"]["ErrorBody"]["properties"]["code"]["description"]
        for code in ("draining", "forbidden"):
            self.assertIn(code, code_doc)
        ok = {"error": {"code": "draining", "message": "暂停接单", "retryable": True}}
        self.assertEqual(self.schema.validate(ok, "Error"), [])

    def test_drain_schemas(self):
        status = {"draining": True, "since": "2026-12-10T08:00:00Z", "reason": "M-724", "idle": False, "drained": False,
                  "running": 1, "dispatching": 0, "uploads_in_progress": 0, "queued": 3, "orphans": 0,
                  "active_jobs": [{"id": "jf-1", "state": "running", "assigned_to": "mouse-mi-14"}]}
        self.assertEqual(self.schema.validate(status, "DrainStatus"), [])
        bad = dict(status, since="yesterday")
        self.assertTrue(self.schema.validate(bad, "DrainStatus"))
        self.assertEqual(self.schema.validate({}, "DrainRequest"), [])
        self.assertEqual(self.schema.validate({"reason": "M-724 批 D"}, "DrainRequest"), [])
        self.assertTrue(self.schema.validate({"reason": "x", "paused": True}, "DrainRequest"))
        self.assertTrue(self.schema.validate({"reason": "x" * 201}, "DrainRequest"))

    def test_examples_validate(self):
        mapping = {
            "job-request.json": "JobRequest",
            "job-request-http.json": "JobRequest",
            "capabilities-worker.json": "Capabilities",
            "job-succeeded.json": "Job",
            "job-failed.json": "Job",
        }
        files = sorted(os.path.basename(p) for p in glob.glob(os.path.join(EXAMPLES, "*.json")))
        self.assertEqual(files, sorted(mapping))
        for name, schema_name in mapping.items():
            with open(os.path.join(EXAMPLES, name), encoding="utf-8") as f:
                value = json.load(f)
            self.assertEqual(self.schema.validate(value, schema_name), [], name)

    def test_request_rejects_ffmpeg_parameters(self):
        with open(os.path.join(EXAMPLES, "job-request.json"), encoding="utf-8") as f:
            req = json.load(f)
        req["target"]["video"]["ffmpeg_args"] = "-preset slow"
        errs = self.schema.validate(req, "JobRequest")
        self.assertTrue(any("ffmpeg_args" in e for e in errs), errs)

    def test_validator_type_rules(self):
        s = self.schema
        self.assertTrue(s.errors(True, {"type": "integer"}), "bool 不能当 integer")
        self.assertFalse(s.errors(3, {"type": "integer"}))
        self.assertFalse(s.errors(None, {"type": ["string", "null"]}))
        self.assertTrue(s.errors("x", {"type": "string", "pattern": "^/"}))
        self.assertTrue(s.errors(5, {"type": "integer", "maximum": 4}))
        self.assertTrue(s.errors({"a": 1}, {"type": "object", "required": ["b"]}))
        self.assertTrue(s.errors({"a": 1}, {"type": "object", "additionalProperties": False, "properties": {}}))
        one_of = {"oneOf": [{"type": "null"}, {"type": "string"}]}
        self.assertFalse(s.errors(None, one_of))
        self.assertTrue(s.errors(1, one_of))

    def test_source_is_path_xor_uri(self):
        with open(os.path.join(EXAMPLES, "job-request-http.json"), encoding="utf-8") as f:
            req = json.load(f)
        self.assertEqual(self.schema.validate(req, "JobRequest"), [])
        both = json.loads(json.dumps(req))
        both["source"]["path"] = "/media/x.mkv"
        self.assertTrue(self.schema.validate(both, "JobRequest"))
        neither = json.loads(json.dumps(req))
        del neither["source"]["uri"]
        self.assertTrue(self.schema.validate(neither, "JobRequest"))
        bad = json.loads(json.dumps(req))
        bad["source"]["uri"] = "nfs://nas/volume2/x.mkv"
        self.assertTrue(self.schema.validate(bad, "JobRequest"), "v1 只接受 file / http(s)")
        # oneOf 不能吞掉同一对象里其它字段的校验
        extra = json.loads(json.dumps(req))
        extra["source"]["ffmpeg"] = "-re"
        self.assertTrue(any("ffmpeg" in e for e in self.schema.validate(extra, "JobRequest")))

    def test_output_directory_xor_upload(self):
        with open(os.path.join(EXAMPLES, "job-request-http.json"), encoding="utf-8") as f:
            req = json.load(f)
        req["output"]["directory"] = "/media/out"
        self.assertTrue(self.schema.validate(req, "JobRequest"))
        del req["output"]["directory"]
        req["output"]["upload"]["url"] = "http://h/files/v1/x/out"   # 必须以 / 结尾
        self.assertTrue(self.schema.validate(req, "JobRequest"))

    def test_validator_not_and_max_items(self):
        s = self.schema
        self.assertTrue(s.errors({"a": 1, "b": 2}, {"type": "object", "not": {"required": ["a", "b"]}}))
        self.assertFalse(s.errors({"a": 1}, {"type": "object", "not": {"required": ["a", "b"]}}))
        self.assertTrue(s.errors([1, 2, 3], {"type": "array", "maxItems": 2}))

    def test_basename_cannot_contain_slash(self):
        with open(os.path.join(EXAMPLES, "job-request.json"), encoding="utf-8") as f:
            req = json.load(f)
        for bad in ("a/b", "../x", "/abs", "nul\u0000x"):
            req["output"]["basename"] = bad
            self.assertTrue(self.schema.validate(req, "JobRequest"), bad)


if __name__ == "__main__":
    unittest.main()
