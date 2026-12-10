"""接口定义本身：引用都能解析、示例符合 schema、校验器能挡住典型错误。"""

import glob
import json
import os
import unittest

import tow_api

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
EXAMPLES = os.path.join(ROOT, "api", "examples")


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
        self.assertEqual(sorted(doc["paths"]), ["/v1/capabilities", "/v1/jobs", "/v1/jobs/{id}"])
        self.assertEqual(sorted(doc["paths"]["/v1/jobs/{id}"]), ["delete", "get", "parameters"])
        self.assertEqual(doc["security"], [{"bearer": []}])

    def test_all_refs_resolve(self):
        refs = set(_refs(self.schema.doc))
        self.assertTrue(refs)
        for ref in refs:
            self.schema._resolve(ref)

    def test_every_operation_declares_401(self):
        for path, ops in self.schema.doc["paths"].items():
            for method, op in ops.items():
                if method == "parameters":
                    continue
                self.assertIn("401", op["responses"], "%s %s" % (method, path))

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
