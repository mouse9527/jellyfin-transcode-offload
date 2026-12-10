import copy
import json
import os
import unittest

import fake_backend
import tow_api

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))


def example_request():
    with open(os.path.join(ROOT, "api", "examples", "job-request.json"), encoding="utf-8") as f:
        return json.load(f)


class TargetMatch(unittest.TestCase):
    def setUp(self):
        self.caps = fake_backend.default_caps()
        self.target = example_request()["target"]

    def test_example_fits(self):
        self.assertIsNone(tow_api.target_unsupported_reason(self.target, self.caps))

    def test_each_limit(self):
        cases = [
            (("video", "level"), "6.1"),
            (("video", "max_width"), 7680),
            (("video", "bitrate_kbps"), 80000),
            (("video", "profile"), "high"),
            (("audio", "channels"), 8),
            (("subtitles", "mode"), "burn_in"),
        ]
        for (section, key), value in cases:
            t = copy.deepcopy(self.target)
            t[section][key] = value
            self.assertIsNotNone(tow_api.target_unsupported_reason(t, self.caps), (section, key, value))

    def test_codec_missing(self):
        t = copy.deepcopy(self.target)
        t["video"]["codec"] = "h264"
        t["video"]["profile"] = "high"
        self.assertIn("h264", tow_api.target_unsupported_reason(t, self.caps))

    def test_dynamic_range(self):
        caps = copy.deepcopy(self.caps)
        caps["video"][0]["dynamic_ranges"] = ["sdr"]
        self.assertIsNotNone(tow_api.target_unsupported_reason(self.target, caps))

    def test_level_compare_is_numeric(self):
        caps = copy.deepcopy(self.caps)
        caps["video"][0]["max_level"] = "5"
        t = copy.deepcopy(self.target)
        t["video"]["level"] = "4.1"
        self.assertIsNone(tow_api.target_unsupported_reason(t, caps))
        t["video"]["level"] = "5.1"
        self.assertIsNotNone(tow_api.target_unsupported_reason(t, caps))

    def test_same_request_ignores_key_order(self):
        a = example_request()
        b = json.loads(json.dumps(a, sort_keys=True))
        self.assertTrue(tow_api.same_request(a, b))
        b["priority"] = 0
        self.assertFalse(tow_api.same_request(a, b))


if __name__ == "__main__":
    unittest.main()
