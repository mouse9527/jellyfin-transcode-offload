"""契约测试：调度服务（后面接两台假手机）。"""

import unittest

import contract_suite
import scheduler_fixture


class SchedulerContract(contract_suite.ContractSuite, unittest.TestCase):
    happy_timeout = 15.0

    def setUp(self):
        self.env = scheduler_fixture.Env()
        self.base_url = self.env.base_url
        self.token = scheduler_fixture.CALLER_TOKEN
        self.admin_token = scheduler_fixture.ADMIN_TOKEN

    def tearDown(self):
        self.env.cleanup()

    def make_request(self, job_id, slow=False):
        return scheduler_fixture.request(job_id, name="M %s" % job_id, slow=slow)


if __name__ == "__main__":
    unittest.main()
