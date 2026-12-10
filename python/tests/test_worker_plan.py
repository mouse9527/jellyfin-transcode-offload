"""worker 的纯函数：ffmpeg 命令、字幕规划、原片检查、成品校验、进度解析。"""

import copy
import unittest

import tow_worker
import worker_fixture

CFG = tow_worker.merge(tow_worker.DEFAULT_CONFIG, {"ffmpeg": ["ffmpeg"]})
TARGET = worker_fixture.hdr_request("x", "/m/a.mkv", "a - 2160p HEVC HDR10")["target"]


def flag(args, name):
    return args[args.index(name) + 1]


class FfmpegArgs(unittest.TestCase):
    def test_m707_parameters(self):
        probe = worker_fixture.source_probe()
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", probe, TARGET, "/m/out.mp4.part", [])
        self.assertEqual(args[0], "ffmpeg")
        self.assertEqual(flag(args, "-i"), "/m/a.mkv")
        self.assertEqual(flag(args, "-c:v"), "hevc_mediacodec")
        self.assertEqual(flag(args, "-codec_name"), "c2.qti.hevc.encoder.hdr")
        self.assertEqual(flag(args, "-profile:v"), "main10")
        self.assertEqual(flag(args, "-level:v"), "h5.1")
        self.assertEqual(flag(args, "-bitrate_mode"), "cbr")
        self.assertEqual(flag(args, "-b:v"), "35000k")
        self.assertEqual(flag(args, "-tag:v"), "hvc1")
        self.assertEqual(flag(args, "-c:a"), "aac")
        self.assertEqual(flag(args, "-b:a"), "384k")
        self.assertEqual(flag(args, "-ac"), "6")
        self.assertEqual(flag(args, "-map_chapters"), "-1")
        self.assertEqual(args[-3:], ["-f", "mp4", "/m/out.mp4.part"])
        self.assertNotIn("-vf", args)
        self.assertNotIn("-movflags", args)

    def test_sdr_uses_sdr_encoder(self):
        t = copy.deepcopy(TARGET)
        t["video"].update(dynamic_range="sdr", profile="main", level="4.1", max_width=1920, max_height=1080, bitrate_kbps=10000)
        probe = worker_fixture.source_probe(width=1920, height=1080, transfer="bt709")
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", probe, t, "/m/o.part", [])
        self.assertEqual(flag(args, "-codec_name"), "c2.qti.hevc.encoder")
        self.assertEqual(flag(args, "-level:v"), "h4.1")

    def test_scales_only_when_over_limit(self):
        probe = worker_fixture.source_probe(width=4096, height=2160)
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", probe, TARGET, "/m/o.part", [])
        self.assertEqual(flag(args, "-vf"), "scale=3840:2024")
        self.assertIsNone(tow_worker.scaled_size(3840, 1608, 3840, 2160))

    def test_audio_channels_follow_source_when_fewer(self):
        probe = worker_fixture.source_probe(audio=(("eac3", 2, "eng"),))
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", probe, TARGET, "/m/o.part", [])
        self.assertEqual(flag(args, "-ac"), "2")

    def test_audio_language_preference(self):
        probe = worker_fixture.source_probe(audio=(("truehd", 8, "eng"), ("ac3", 6, "chi")))
        t = copy.deepcopy(TARGET)
        t["audio"]["languages"] = ["chi"]
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", probe, t, "/m/o.part", [])
        self.assertEqual(args.count("-map"), 2)
        self.assertIn("0:2", args)

    def test_embedded_subtitles_are_extra_outputs(self):
        subs = [{"index": 3, "path": "/m/o.chi.srt", "format": "srt", "language": "chi"},
                {"index": 4, "path": "/m/o.eng.ass", "format": "ass", "language": "eng"}]
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", subs)
        tail = args[args.index("/m/o.part") + 1:]
        self.assertEqual(tail, ["-map", "0:3", "-c:s", "srt", "-f", "srt", "/m/o.chi.srt.part",
                                "-map", "0:4", "-c:s", "copy", "-f", "ass", "/m/o.eng.ass.part"])

    def test_no_ffmpeg_args_from_request(self):
        # 目标规格里没有任何能直接变成 ffmpeg 参数的自由文本；命令只来自配置和规格枚举值
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", [])
        for v in TARGET["video"].values():
            if isinstance(v, str):
                self.assertNotIn(" ", v)
        self.assertTrue(all(isinstance(a, str) for a in args))


class Subtitles(unittest.TestCase):
    def plan(self, subs, files=(), target=None):
        probe = worker_fixture.source_probe(subs=subs)
        return tow_worker.plan_subtitles(probe, "/m/A (2020)/A (2020).mkv", "A (2020) - 2160p HEVC HDR10", "/m/A (2020)",
                                         target or {"mode": "sidecar_text"}, listdir=lambda d: list(files))

    def test_text_graphic_and_external(self):
        emb, ext, skipped = self.plan(
            [("subrip", "chi", False), ("hdmv_pgs_subtitle", "eng", False), ("ass", "jpn", False), ("subrip", "chi", True)],
            files=["A (2020).mkv", "A (2020).zh.srt", "A (2020).en.ass", "other.srt", "A (2020) - 2160p HEVC HDR10.mp4"])
        self.assertEqual([e["path"] for e in emb], [
            "/m/A (2020)/A (2020) - 2160p HEVC HDR10.chi.srt",
            "/m/A (2020)/A (2020) - 2160p HEVC HDR10.jpn.ass",
            "/m/A (2020)/A (2020) - 2160p HEVC HDR10.chi.forced.srt",
        ])
        self.assertEqual(skipped, [{"codec": "hdmv_pgs_subtitle", "language": "eng", "reason": "graphic_no_ocr"}])
        self.assertEqual([(e["src"], e["path"]) for e in ext], [
            ("/m/A (2020)/A (2020).en.ass", "/m/A (2020)/A (2020) - 2160p HEVC HDR10.en.ass"),
            ("/m/A (2020)/A (2020).zh.srt", "/m/A (2020)/A (2020) - 2160p HEVC HDR10.zh.srt"),
        ])

    def test_duplicate_language_gets_number(self):
        emb, _, _ = self.plan([("subrip", "chi", False), ("subrip", "chi", False)])
        self.assertEqual([e["path"].rsplit("/", 1)[1] for e in emb],
                         ["A (2020) - 2160p HEVC HDR10.chi.srt", "A (2020) - 2160p HEVC HDR10.chi.2.srt"])

    def test_language_filter_and_drop(self):
        emb, ext, skipped = self.plan([("subrip", "chi", False), ("subrip", "eng", False)], files=["A (2020).en.srt"],
                                      target={"mode": "sidecar_text", "languages": ["chi"]})
        self.assertEqual(len(emb), 1)
        self.assertEqual(ext, [])
        self.assertEqual({s["reason"] for s in skipped}, {"language_filtered"})
        self.assertEqual(self.plan([("subrip", "chi", False)], target={"mode": "drop"}), ([], [], []))


class SourceCheck(unittest.TestCase):
    def test_hdr10_ok(self):
        tow_worker.check_source(worker_fixture.source_probe(), TARGET)

    def test_dv_p5_rejected(self):
        probe = worker_fixture.source_probe(dovi={"dv_profile": 5, "dv_bl_signal_compatibility_id": 0})
        with self.assertRaises(tow_worker.JobFailure) as cm:
            tow_worker.check_source(probe, TARGET)
        self.assertEqual(cm.exception.code, "unsupported_source")

    def test_dv_p8_with_hdr10_base_ok(self):
        probe = worker_fixture.source_probe(dovi={"dv_profile": 8, "dv_bl_signal_compatibility_id": 1, "rpu_present_flag": 1})
        tow_worker.check_source(probe, TARGET)

    def test_sdr_source_cannot_become_hdr10(self):
        with self.assertRaises(tow_worker.JobFailure):
            tow_worker.check_source(worker_fixture.source_probe(transfer="bt709"), TARGET)

    def test_hdr_source_cannot_become_sdr(self):
        t = copy.deepcopy(TARGET)
        t["video"]["dynamic_range"] = "sdr"
        with self.assertRaises(tow_worker.JobFailure):
            tow_worker.check_source(worker_fixture.source_probe(), t)


class Verify(unittest.TestCase):
    def good(self):
        return {"container": "mp4", "duration_s": 120.0, "size_bytes": 1,
                "video": {"codec": "hevc", "profile": "Main 10", "level": "5.1", "width": 3840, "height": 1608,
                          "pix_fmt": "yuv420p10le", "color_transfer": "smpte2084", "hdr10": True, "bitrate_kbps": 35000},
                "audio": [{"codec": "aac", "channels": 6, "language": "chi"}]}

    def check(self, mutate):
        s = self.good()
        mutate(s)
        return tow_worker.verify_output(s, TARGET, 120.0, tow_worker.DEFAULT_CONFIG["verify"])

    def test_good(self):
        self.assertEqual(self.check(lambda s: None), [])

    def test_each_problem(self):
        cases = [
            lambda s: s["video"].update(codec="h264"),
            lambda s: s["video"].update(profile="Main"),
            lambda s: s["video"].update(level="6.1"),
            lambda s: s["video"].update(level=None),
            lambda s: s["video"].update(width=4096),
            lambda s: s["video"].update(hdr10=False, color_transfer="bt709"),
            lambda s: s.update(audio=[]),
            lambda s: s["audio"][0].update(codec="ac3"),
            lambda s: s["audio"][0].update(channels=8),
            lambda s: s.update(duration_s=100.0),
        ]
        for i, c in enumerate(cases):
            self.assertTrue(self.check(c), "case %d" % i)

    def test_duration_tolerance_scales(self):
        s = self.good()
        s["duration_s"] = 10000.0 + 40
        self.assertEqual(tow_worker.verify_output(s, TARGET, 10000.0, tow_worker.DEFAULT_CONFIG["verify"]), [])
        s["duration_s"] = 10000.0 + 60
        self.assertTrue(tow_worker.verify_output(s, TARGET, 10000.0, tow_worker.DEFAULT_CONFIG["verify"]))


class Misc(unittest.TestCase):
    def test_level_string(self):
        self.assertEqual(tow_worker.level_string("hevc", 153), "5.1")
        self.assertEqual(tow_worker.level_string("hevc", 150), "5")
        self.assertEqual(tow_worker.level_string("hevc", 183), "6.1")
        self.assertEqual(tow_worker.level_string("h264", 41), "4.1")
        self.assertIsNone(tow_worker.level_string("hevc", None))

    def test_progress(self):
        st = {}
        for line in ["out_time_us=12500000", "speed=1.72x", "speed=N/A", "progress=continue", "bogus"]:
            tow_worker.parse_progress_line(line, st)
        self.assertEqual(st, {"out_time_s": 12.5, "speed": 1.72})
        tow_worker.parse_progress_line("progress=end", st)
        self.assertTrue(st["end"])

    def test_within_roots(self):
        self.assertTrue(tow_worker.within_roots("/tmp", ["/tmp"]))
        self.assertFalse(tow_worker.within_roots("/tmpx/a", ["/tmp"]))
        self.assertFalse(tow_worker.within_roots("/tmp/../etc/passwd", ["/tmp"]))

    def test_summarize(self):
        s = tow_worker.summarize(worker_fixture.source_probe(), 42)
        self.assertEqual(s["video"]["level"], "6.1")
        self.assertTrue(s["video"]["hdr10"])
        self.assertEqual(s["audio"][0]["codec"], "truehd")
        self.assertEqual(s["size_bytes"], 42)


if __name__ == "__main__":
    unittest.main()
