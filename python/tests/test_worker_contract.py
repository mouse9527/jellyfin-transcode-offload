"""契约测试：真实的手机 worker 代码 + 假 ffmpeg/ffprobe。"""

import unittest

import contract_suite
import tow_worker
import worker_fixture

TOKEN = "worker-token"


class WorkerContract(contract_suite.ContractSuite, unittest.TestCase):
    happy_timeout = 20.0

    def setUp(self):
        self.env = worker_fixture.Env()
        self.worker, self.srv = tow_worker.start(self.env.cfg, tokens=[TOKEN])
        self.base_url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.token = TOKEN

    def tearDown(self):
        with self.worker.lock:
            self.worker.stopping = True
            for jid in list(self.worker.jobs):
                self.worker.cancel_flags[jid] = True
            self.worker.wake.notify_all()
        self.srv.shutdown()
        self.srv.server_close()
        self.env.cleanup()

    def make_request(self, job_id, slow=False):
        name = "Movie %s%s (2023)" % (job_id, " slow" if slow else "")
        src = self.env.add_source("Movie/%s/%s.mkv" % (name, name))
        return worker_fixture.hdr_request(job_id, src, "%s - 2160p HEVC HDR10" % name)


if __name__ == "__main__":
    unittest.main()
