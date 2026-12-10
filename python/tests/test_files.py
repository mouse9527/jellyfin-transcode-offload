"""存储协议：HTTP 源（Range）、上传（大小 + SHA-256、不覆盖、文件名白名单）、授权收回。"""

import errno
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

import tow_files


def _wait(pred, timeout=2.0):
    deadline = time.time() + timeout
    while not pred():
        if time.time() > deadline:
            raise AssertionError("等不到条件成立")
        time.sleep(0.01)


def _raise(err):
    def f(*_a):
        raise OSError(err, os.strerror(err))
    return f


class _NoOsLink:
    """模拟 Android（Termux）构建的 Python：os 模块里没有 link。"""

    def __enter__(self):
        self.saved = os.__dict__.pop("link", None)
        return self

    def __exit__(self, *_exc):
        if self.saved is not None:
            os.link = self.saved


class Place(unittest.TestCase):
    """发布：只用硬链接，目标已存在时不覆盖；不支持硬链接就失败，不退回 rename。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tow-place-")
        self.tmp = os.path.join(self.dir, ".x.upload")
        self.final = os.path.join(self.dir, "x.mp4")
        with open(self.tmp, "w") as f:
            f.write("new")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_places_and_removes_tmp(self):
        self.assertTrue(tow_files._place_no_overwrite(self.tmp, self.final))
        self.assertEqual(os.listdir(self.dir), ["x.mp4"])

    def test_target_appeared_meanwhile_is_kept(self):
        with open(self.final, "w") as f:
            f.write("someone else")
        self.assertFalse(tow_files._place_no_overwrite(self.tmp, self.final))
        with open(self.final) as f:
            self.assertEqual(f.read(), "someone else")

    def test_no_hardlink_raises(self):
        for err in (errno.EPERM, errno.EXDEV, errno.EOPNOTSUPP):
            with self.assertRaises(tow_files.NoExclusivePublish):
                tow_files._place_no_overwrite(self.tmp, self.final, link=_raise(err))
            self.assertFalse(os.path.exists(self.final))

    def test_without_os_link_counts_as_no_hardlink(self):
        # 没有 os.link：按「不支持硬链接」失败，不退回 rename、不覆盖；临时文件留给调用方删
        with _NoOsLink():
            self.assertFalse(hasattr(os, "link"))
            with self.assertRaises(tow_files.NoExclusivePublish) as cm:
                tow_files._place_no_overwrite(self.tmp, self.final)
        self.assertEqual(cm.exception.errno, errno.ENOSYS)
        self.assertFalse(os.path.exists(self.final))
        self.assertTrue(os.path.exists(self.tmp))

    def test_os_link_looked_up_at_call_time(self):
        # 不是加载时绑定的：调用时换掉 os.link 会生效
        calls = []
        saved = os.link
        os.link = lambda a, b: (calls.append((a, b)), saved(a, b))
        try:
            self.assertTrue(tow_files._place_no_overwrite(self.tmp, self.final))
        finally:
            os.link = saved
        self.assertEqual(calls, [(self.tmp, self.final)])

    def test_other_errors_propagate(self):
        with self.assertRaises(OSError) as cm:
            tow_files._place_no_overwrite(self.tmp, self.final, link=_raise(errno.EIO))
        self.assertNotIsInstance(cm.exception, tow_files.NoExclusivePublish)


class LoadWithoutOsLink(unittest.TestCase):
    """worker、调度服务等模块在没有 os.link 的 Python 上要能加载（M-736 实测 Termux 的 Python 3.14 一加载就崩）。
    在子进程里删掉 os.link 再 import，免得影响本进程已经加载的模块。"""

    def test_all_modules_import_and_place_fails_cleanly(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import os, sys, tempfile\n"
            "del os.link\n"
            "sys.path.insert(0, %r)\n"
            "import tow_api, tow_files, tow_worker, tow_scheduler, fake_backend\n"
            "d = tempfile.mkdtemp()\n"
            "tmp = os.path.join(d, 't'); open(tmp, 'w').close()\n"
            "try:\n"
            "    tow_files._place_no_overwrite(tmp, os.path.join(d, 'f'))\n"
            "except tow_files.NoExclusivePublish:\n"
            "    print('no-exclusive-publish')\n"
        ) % here
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "no-exclusive-publish")


class AllowedNames(unittest.TestCase):
    def test_names(self):
        b = "流浪地球2 (2023) - 2160p HEVC HDR10"
        ok = [b + ".mp4", b + ".chi.srt", b + ".und.forced.ass", b + ".eng.2.vtt"]
        bad = ["x.mp4", b + ".mkv", b + ".srt", "../" + b + ".mp4", b + "/.mp4", "." + b + ".mp4",
               b + ".mp4.part", b + "..srt", b + ".chi..srt", ""]
        for n in ok:
            self.assertTrue(tow_files.allowed_name(n, b), n)
        for n in bad:
            self.assertFalse(tow_files.allowed_name(n, b), n)


class Ranges(unittest.TestCase):
    def test_parse(self):
        self.assertIsNone(tow_files.parse_range(None, 100))
        self.assertEqual(tow_files.parse_range("bytes=0-9", 100), (0, 9))
        self.assertEqual(tow_files.parse_range("bytes=90-", 100), (90, 99))
        self.assertEqual(tow_files.parse_range("bytes=-10", 100), (90, 99))
        self.assertEqual(tow_files.parse_range("bytes=50-1000", 100), (50, 99))
        for bad in ("bytes=100-", "bytes=5-1", "bytes=-0", "items=0-1", "bytes=-"):
            with self.assertRaises(ValueError, msg=bad):
                tow_files.parse_range(bad, 100)


class Server(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tow-files-")
        self.src = os.path.join(self.dir, "src.mkv")
        self.data = os.urandom(3 * 1024 * 1024 + 123)
        with open(self.src, "wb") as f:
            f.write(self.data)
        self.sub = os.path.join(self.dir, "src.chi.srt")
        with open(self.sub, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\n你好\n")
        self.out = os.path.join(self.dir, "out")
        os.mkdir(self.out)
        self.token = tow_files.new_token()
        self.basename = "Film (2023) - 2160p HEVC HDR10"
        self.grants = {self.token: {"source_path": self.src, "out_dir": self.out, "basename": self.basename,
                                    "subtitles": [self.sub]}}
        self.commits = []
        self.srv = tow_files.start_file_server(self.grants.get, "127.0.0.1", 0,
                                               on_commit=lambda *a: self.commits.append(a), space_margin=0)
        self.base = "http://127.0.0.1:%d/files/v1/%s/" % (self.srv.server_address[1], self.token)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    # ------------------------------------------------------------ 读

    def test_source_full_and_ranges(self):
        self.assertEqual(tow_files.head_size(self.base + "source"), len(self.data))
        status, h, body = self.get("source")
        self.assertEqual((status, body), (200, self.data))
        self.assertEqual(h.get("Accept-Ranges"), "bytes")
        status, h, body = self.get("source", {"Range": "bytes=1000-1999"})
        self.assertEqual((status, body), (206, self.data[1000:2000]))
        self.assertEqual(h.get("Content-Range"), "bytes 1000-1999/%d" % len(self.data))
        status, _, body = self.get("source", {"Range": "bytes=-5"})
        self.assertEqual(body, self.data[-5:])
        status, _, _ = self.get("source", {"Range": "bytes=%d-" % len(self.data)})
        self.assertEqual(status, 416)

    def test_subtitle_download(self):
        dest = os.path.join(self.dir, "dl.srt")
        tow_files.download(self.base + "sub/0", dest)
        with open(dest, encoding="utf-8") as f:
            self.assertIn("你好", f.read())
        self.assertEqual(self.get("sub/1")[0], 404)

    def test_unknown_or_revoked_grant(self):
        other = "http://127.0.0.1:%d/files/v1/%s/source" % (self.srv.server_address[1], tow_files.new_token())
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.head_size(other)
        self.assertEqual(cm.exception.code, "source_missing")
        self.grants.clear()
        self.assertEqual(self.get("source")[0], 404)

    def test_missing_source_file(self):
        os.remove(self.src)
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.head_size(self.base + "source")
        self.assertFalse(cm.exception.retryable)

    # ------------------------------------------------------------ 写

    def _local(self, name, size=2 * 1024 * 1024 + 7):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(os.urandom(size))
        return p

    def test_upload_places_file_and_reports_commit(self):
        name = self.basename + ".mp4"
        url = tow_files.join(self.base + "out/", name)
        self.assertEqual(tow_files.probe_out(url), "absent")
        local = self._local("x.mp4")
        seen = []
        res = tow_files.upload(url, local, progress=lambda s, t: seen.append(s))
        final = os.path.join(self.out, name)
        self.assertEqual(res["path"], final)
        with open(local, "rb") as a, open(final, "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertEqual(res["sha256"], tow_files.sha256_file(local))
        self.assertEqual(self.commits[0][1:3], (name, final))
        self.assertTrue(seen)
        self.assertEqual(tow_files.probe_out(url), "exists")
        self.assertEqual([n for n in os.listdir(self.out)], [name], "不留临时文件")

    def test_active_uploads_counted(self):
        # drain 判空闲要知道有没有上传正在往存储写：PUT 期间算 1，结束（成功或失败）回到 0
        self.assertEqual(self.srv.active_uploads(), 0)
        seen = []

        def during(_sent, _total):
            if seen:
                return
            deadline = time.time() + 2
            while self.srv.active_uploads() < 1 and time.time() < deadline:
                time.sleep(0.01)
            seen.append(self.srv.active_uploads())

        tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"), self._local("x.mp4", 3 * 1024 * 1024),
                         progress=during)
        self.assertEqual(seen[:1], [1])
        _wait(lambda: self.srv.active_uploads() == 0)
        with self.assertRaises(tow_files.TransferError):
            tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"), self._local("y.mp4", 10),
                             sha256="0" * 64)
        _wait(lambda: self.srv.active_uploads() == 0)

    def test_upload_never_overwrites(self):
        name = self.basename + ".chi.srt"
        with open(os.path.join(self.out, name), "w") as f:
            f.write("人工放的")
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.upload(tow_files.join(self.base + "out/", name), self._local("s.srt", 100))
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("output_exists", False))
        with open(os.path.join(self.out, name)) as f:
            self.assertEqual(f.read(), "人工放的")

    def test_upload_hash_mismatch_is_rejected(self):
        name = self.basename + ".mp4"
        local = self._local("x.mp4", 4096)
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.upload(tow_files.join(self.base + "out/", name), local, sha256="0" * 64)
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("upload_failed", True))
        self.assertEqual(os.listdir(self.out), [])

    def test_upload_rejects_bad_names(self):
        for name in ("other.mp4", "../escape.mp4", self.basename + ".mkv"):
            url = tow_files.join(self.base + "out/", name)
            self.assertIn(tow_files.probe_out(url), ("bad_name", "absent", "error"))
            with self.assertRaises(tow_files.TransferError):
                tow_files.upload(url, self._local("b.bin", 10))
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual(os.listdir(os.path.dirname(self.out)).count("escape.mp4"), 0)

    def test_upload_after_revoke(self):
        url = tow_files.join(self.base + "out/", self.basename + ".mp4")
        self.grants.clear()
        self.assertEqual(tow_files.probe_out(url), "unknown_grant")
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.upload(url, self._local("x.mp4", 10))
        self.assertFalse(cm.exception.retryable)

    def test_revoked_during_upload_is_not_published(self):
        # 长上传只在开始时查过授权；传到一半任务被取消（授权收回）→ 只删临时文件，不发布、不登记
        name = self.basename + ".mp4"
        url = tow_files.join(self.base + "out/", name)
        local = self._local("x.mp4", 3 * 1024 * 1024)

        def revoke_once(sent, _total):
            self.grants.clear()

        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.upload(url, local, progress=revoke_once)
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("upload_failed", False))
        self.assertEqual(os.listdir(self.out), [], "不发布、不留临时文件")
        self.assertEqual(self.commits, [])

    def test_publish_guard_is_used(self):
        calls = []

        class Revoked:
            def __init__(self, token):
                calls.append(token)

            def __enter__(self):
                raise tow_files.GrantRevoked()

            def __exit__(self, *a):
                return False

        self.srv.publish_guard = Revoked
        with self.assertRaises(tow_files.TransferError):
            tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"), self._local("x.mp4", 10))
        self.assertEqual(calls, [self.token])
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual(self.commits, [])

    def test_upload_without_os_link_fails_instead_of_rename(self):
        # 文件端口所在的 Python 没有 os.link：上传失败（不可重试），不退回 rename，不留文件
        with _NoOsLink():
            with self.assertRaises(tow_files.TransferError) as cm:
                tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"), self._local("x.mp4", 10))
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("upload_failed", False))
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual(self.commits, [])

    def test_no_hardlink_support_fails_instead_of_rename(self):
        orig = tow_files._place_no_overwrite

        def no_link(tmp, final):
            return orig(tmp, final, link=_raise(errno.EPERM))

        tow_files._place_no_overwrite = no_link
        try:
            with self.assertRaises(tow_files.TransferError) as cm:
                tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"), self._local("x.mp4", 10))
        finally:
            tow_files._place_no_overwrite = orig
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("upload_failed", False))
        self.assertEqual(os.listdir(self.out), [])
        self.assertEqual(self.commits, [])

    def test_upload_requires_space(self):
        self.srv.space_margin = 1 << 60
        with self.assertRaises(tow_files.TransferError) as cm:
            tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"), self._local("x.mp4", 10))
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("no_space", True))

    def test_cancel_during_upload(self):
        class Stop(Exception):
            pass

        def check():
            raise Stop()

        with self.assertRaises(Stop):
            tow_files.upload(tow_files.join(self.base + "out/", self.basename + ".mp4"),
                             self._local("x.mp4"), sha256=hashlib.sha256(b"").hexdigest(), check=check)
        self.assertFalse(os.path.exists(os.path.join(self.out, self.basename + ".mp4")))


if __name__ == "__main__":
    unittest.main()
