"""契约测试自检：跑在内存假后端上，证明测试本身是对的；worker / 调度服务的 PR 用同一套。"""

import unittest

import contract_suite
import fake_backend
import tow_api

TOKEN = "contract-token"


class FakeBackendContract(contract_suite.ContractSuite, unittest.TestCase):
    happy_timeout = 10.0

    def setUp(self):
        self.backend = fake_backend.FakeBackend(run_s=0.3, slow_s=30.0)
        self.srv = tow_api.start_server(self.backend, "127.0.0.1", 0, [TOKEN])
        self.base_url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.token = TOKEN

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def make_request(self, job_id, slow=False):
        return {
            "id": job_id,
            "source": {"path": "/media/videostation/Movie/A (2020)/A (2020).mkv"},
            "output": {"basename": "A (2020) - 2160p HEVC HDR10" + (" slow" if slow else "")},
            "target": {
                "container": "mp4",
                "video": {"codec": "hevc", "profile": "main10", "level": "5.1", "max_width": 3840, "max_height": 2160,
                          "dynamic_range": "hdr10", "rate_control": "cbr", "bitrate_kbps": 35000},
                "audio": {"codec": "aac", "channels": 6, "bitrate_kbps": 384},
                "subtitles": {"mode": "sidecar_text"},
            },
        }


class ServerBehaviour(unittest.TestCase):
    def setUp(self):
        self.srv = tow_api.start_server(fake_backend.FakeBackend(), "127.0.0.1", 0, ["a", "b"])
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_multiple_tokens(self):
        for t in ("a", "b"):
            status, _ = tow_api.Client(self.base, t).call("GET", "/v1/capabilities")
            self.assertEqual(status, 200)

    def test_unknown_path(self):
        status, body = tow_api.Client(self.base, "a").call("GET", "/v2/jobs")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

    def test_requires_a_token(self):
        with self.assertRaises(ValueError):
            tow_api.ApiServer(("127.0.0.1", 0), fake_backend.FakeBackend(), [""], tow_api.Schema())


if __name__ == "__main__":
    unittest.main()
