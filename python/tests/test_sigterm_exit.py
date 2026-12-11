"""worker / 调度服务收到 SIGTERM 要在几秒内正常退出（返回码 0）。

M-770：主线程原来停在没有超时的 stop.wait() 上。信号被内核交给子线程（tow-runner、tow-http、tow-dispatch）时，
C 层只记下「有信号」，Python 的信号处理函数要等主线程再执行字节码才跑；主线程一直阻塞在锁上，就永远不退出。
现在两个服务都用 tow_api.wait_for_exit_signal()：处理函数只记标志，主线程每秒检查一次。

每个服务测两种投递方式：
- process：从外面 os.kill(pid, SIGTERM)，内核自己挑线程（Linux 上通常是主线程）；
- thread：子进程在调 main() 之前先起一个「接信号」线程，再在主线程屏蔽 SIGTERM，之后 main() 起的线程都继承屏蔽，
  内核只能把 SIGTERM 交给那个接信号线程 —— 稳定复现手机上看到的情况。
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import tow_api
import tow_scheduler
import worker_fixture

PYDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READY_TIMEOUT_S = 15.0
EXIT_TIMEOUT_S = 5.0

CHILD = r"""
import signal, sys, threading, time
sys.path.insert(0, sys.argv[1])
mod = __import__(sys.argv[2])
if sys.argv[4] == "thread":
    def sink():
        while True:
            time.sleep(3600)
    threading.Thread(target=sink, name="sig-sink", daemon=True).start()
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
sys.exit(mod.main(["--config", sys.argv[3]]))
"""


@unittest.skipUnless(hasattr(signal, "pthread_sigmask") and hasattr(os, "kill"), "需要 POSIX 信号")
class SigtermExit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tow-sigterm-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, module, cfg, env_extra, mode):
        path = os.path.join(self.tmp, "%s-%s.json" % (module, mode))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        env = dict(os.environ, **env_extra)
        proc = subprocess.Popen([sys.executable, "-c", CHILD, PYDIR, module, path, mode],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
        lines = []
        ready = threading.Event()

        def pump():
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace")
                lines.append(line)
                if "监听" in line:
                    ready.set()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            if not ready.wait(READY_TIMEOUT_S):
                self.fail("%s 没有起来（%s）：%s" % (module, mode, "".join(lines)[-2000:]))
            time.sleep(0.3)  # 让主线程进入等退出信号的循环
            os.kill(proc.pid, signal.SIGTERM)
            try:
                rc = proc.wait(timeout=EXIT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                self.fail("%s 收到 SIGTERM（%s）后 %.0f 秒内没有退出：%s" % (module, mode, EXIT_TIMEOUT_S, "".join(lines)[-2000:]))
            reader.join(timeout=5)
            self.assertEqual(rc, 0, "%s（%s）退出码 %s：%s" % (module, mode, rc, "".join(lines)[-2000:]))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            proc.stderr.close()

    def test_worker_exits_on_sigterm(self):
        env = worker_fixture.Env()
        try:
            cfg = dict(env.cfg, token_file=None, token_env="TOW_TOKEN")  # 令牌走环境变量
            for mode in ("process", "thread"):
                with self.subTest(mode=mode):
                    self._run("tow_worker", cfg, {"TOW_TOKEN": "t"}, mode)
        finally:
            env.cleanup()

    def test_scheduler_exits_on_sigterm(self):
        cfg = tow_scheduler.merge(tow_scheduler.DEFAULT_CONFIG, {
            "listen": "127.0.0.1", "port": 0, "db": os.path.join(self.tmp, "s.sqlite3"),
            # 没有真 worker：端口 9 连不上，健康检查立刻失败，不影响退出
            "workers": [{"name": "phone-a", "url": "http://127.0.0.1:9", "token": "w"}],
            "path_map": [{"caller": "/media/videostation", "worker": "/mnt/nas/VideoStation"}],
            "tick_s": 0.05, "health_s": 0.1, "http_timeout_s": 1.0,
        })
        for mode in ("process", "thread"):
            with self.subTest(mode=mode):
                self._run("tow_scheduler", cfg, {"TOW_CALLER_TOKEN": "c", "TOW_ADMIN_TOKEN": "a"}, mode)


class WaitForExitSignal(unittest.TestCase):
    """处理函数只记标志、不取锁（不能调 Event.set()，见 tow_api.wait_for_exit_signal），主线程定时检查。"""

    def test_handler_only_sets_flag_and_main_loop_returns_signal(self):
        handlers = {}
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            if len(sleeps) == 2:  # 第二次睡觉时「信号到了」：处理函数在主线程的两条字节码之间执行
                handlers[signal.SIGTERM](signal.SIGTERM, None)

        got = tow_api.wait_for_exit_signal(poll_s=1.0, install=handlers.__setitem__, sleep=fake_sleep)
        self.assertEqual(got, signal.SIGTERM)
        self.assertEqual(set(handlers), {signal.SIGTERM, signal.SIGINT})
        self.assertEqual(sleeps, [1.0, 1.0])


if __name__ == "__main__":
    unittest.main()
