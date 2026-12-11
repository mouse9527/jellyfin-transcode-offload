"""worker 的纯函数：ffmpeg 命令、字幕规划、原片检查、成品校验、进度解析。"""

import copy
import os
import shutil
import tempfile
import unittest

import tow_worker
import worker_fixture

CFG = tow_worker.merge(tow_worker.DEFAULT_CONFIG, {"ffmpeg": ["ffmpeg"]})
TARGET = worker_fixture.hdr_request("x", "/m/a.mkv", "a - 2160p HEVC HDR10")["target"]
SDR_TARGET = copy.deepcopy(TARGET)
SDR_TARGET["video"].update(dynamic_range="sdr", profile="main", level="4.1", max_width=1920, max_height=1080,
                           bitrate_kbps=10000)
HDR10_COLOR = {"primaries": "bt2020", "transfer": "smpte2084", "matrix": "bt2020nc"}
SDR_COLOR = {"primaries": "bt709", "transfer": "bt709", "matrix": "bt709"}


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

    def test_hdr10_color_tags(self):
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", [])
        self.assertEqual(flag(args, "-color_primaries"), "bt2020")
        self.assertEqual(flag(args, "-color_trc"), "smpte2084")
        self.assertEqual(flag(args, "-colorspace"), "bt2020nc")
        self.assertNotIn("-color_range", args)
        # HDR 编码器配置保留
        self.assertEqual(flag(args, "-codec_name"), "c2.qti.hevc.encoder.hdr")
        self.assertEqual(flag(args, "-profile:v"), "main10")
        # 色彩参数是成品（mp4）的输出参数：在成品路径之前
        self.assertLess(args.index("-color_trc"), args.index("/m/o.part"))

    def test_sdr_color_tags(self):
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(transfer="bt709"), SDR_TARGET,
                                            "/m/o.part", [])
        self.assertEqual(flag(args, "-color_primaries"), "bt709")
        self.assertEqual(flag(args, "-color_trc"), "bt709")
        self.assertEqual(flag(args, "-colorspace"), "bt709")
        self.assertEqual(flag(args, "-color_range"), "tv")
        self.assertNotIn("smpte2084", args)
        self.assertNotIn("bt2020", args)

    def test_sdr_color_tags_when_source_has_no_color_info(self):
        # M-747 的原片没写色彩信息：照样按目标写死 bt709（M-774）
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(transfer=None), SDR_TARGET,
                                            "/m/o.part", [])
        self.assertEqual([flag(args, f) for f in ("-color_primaries", "-color_trc", "-colorspace", "-color_range")],
                         ["bt709", "bt709", "bt709", "tv"])

    def test_color_tags_override_extra_args(self):
        # 配置里的 extra_args 写了别的色彩参数时，ffmpeg 以最后一次为准，所以目标规格的色彩参数要在后面
        cfg = tow_worker.merge(CFG, {"encoders": {"hevc": {"extra_args": ["-color_trc", "smpte170m"]}}})
        args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(transfer="bt709"), SDR_TARGET,
                                            "/m/o.part", [])
        trc = [args[i + 1] for i, a in enumerate(args) if a == "-color_trc"]
        self.assertEqual(trc, ["smpte170m", "bt709"])

    def test_color_tags_not_on_subtitle_outputs(self):
        subs = [{"index": 3, "path": "/m/o.chi.srt", "format": "srt", "language": "chi"}]
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", subs)
        self.assertEqual(args.count("-color_primaries"), 1)
        self.assertNotIn("-color_primaries", args[args.index("/m/o.part"):])

    def test_hdr10_hevc_metadata_bsf(self):
        # M-777：VUI 色彩字段同一趟用码流过滤器改写成目标值（H.273：9 = bt2020 / bt2020nc，16 = PQ），不写范围
        subs = [{"index": 3, "path": "/m/o.chi.srt", "format": "srt", "language": "chi"}]
        args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", subs)
        self.assertEqual(flag(args, "-bsf:v"),
                         "hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9")
        self.assertEqual(args.count("-bsf:v"), 1)
        # 是成品（mp4）的输出参数：在 -c:v 之后、成品路径之前，不落到字幕输出上
        self.assertLess(args.index("-c:v"), args.index("-bsf:v"))
        self.assertLess(args.index("-bsf:v"), args.index("/m/o.part"))
        # -color_* 照写（mp4 的 colr）
        self.assertEqual(flag(args, "-color_trc"), "smpte2084")

    def test_sdr_hevc_metadata_bsf(self):
        for profile in ("main", "main10"):
            t = copy.deepcopy(SDR_TARGET)
            t["video"]["profile"] = profile
            args = tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(transfer="bt709"), t,
                                                "/m/o.part", [])
            self.assertEqual(flag(args, "-bsf:v"), "hevc_metadata=colour_primaries=1:transfer_characteristics=1:"
                                                   "matrix_coefficients=1:video_full_range_flag=0", profile)
            self.assertLess(args.index("-bsf:v"), args.index("/m/o.part"))
            self.assertEqual(flag(args, "-color_trc"), "bt709")

    def test_hevc_metadata_bsf_keeps_extra_args_bsf(self):
        # 审查 R1：ffmpeg 同一输出流的 -bsf:v 只认最后一个。extra_args 里已配的视频码流过滤器（level=153 即 5.1）
        # 不能被盖掉：合成一条链，已有的在前原样保留，色彩改写接在最后；extra_args 里别的参数不受影响
        cfg = tow_worker.merge(CFG, {"encoders": {"hevc": {
            "extra_args": ["-bsf:v", "hevc_metadata=level=153", "-g", "60"]}}})
        for target, mode in ((TARGET, "hdr10"), (SDR_TARGET, "sdr")):
            args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(), target, "/m/o.part", [])
            self.assertEqual(args.count("-bsf:v"), 1, mode)
            self.assertEqual(flag(args, "-bsf:v"), "hevc_metadata=level=153," + tow_worker.HEVC_METADATA_BSF[mode])
            self.assertLess(args.index("-bsf:v"), args.index("/m/o.part"))
            self.assertEqual(flag(args, "-g"), "60")

    def test_hevc_metadata_bsf_keeps_only_last_matching_extra_bsf(self):
        # 审查 R2：多个 -bsf 命中视频流时 ffmpeg 只用最后一个。原来被盖掉的 filter_units（会剥 SEI、丢 MDCV / CLL）
        # 不能被重新启用：只在最后那条链上接色彩改写
        cfg = tow_worker.merge(CFG, {"encoders": {"hevc": {"extra_args": [
            "-bsf:v", "filter_units=remove_types=39|40", "-bsf:v:0", "hevc_metadata=level=153"]}}})
        args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", [])
        self.assertEqual(args.count("-bsf:v"), 1)
        self.assertNotIn("-bsf:v:0", args)
        self.assertFalse([a for a in args if "filter_units" in a])
        self.assertEqual(flag(args, "-bsf:v"), "hevc_metadata=level=153," + tow_worker.HEVC_METADATA_BSF["hdr10"])

    def test_hevc_metadata_bsf_keeps_last_chain_whole(self):
        # 最后一条本身是链：整条原样保留，色彩改写接在后面；-bsf:0（0 号流就是视频）也算命中视频
        cfg = tow_worker.merge(CFG, {"encoders": {"hevc": {"extra_args": [
            "-bsf:v", "hevc_metadata=level=150", "-bsf:0", "hevc_metadata=level=153,hevc_metadata=tick_rate=24"]}}})
        args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", [])
        self.assertNotIn("-bsf:0", args)
        self.assertEqual(args.count("-bsf:v"), 1)
        self.assertEqual(flag(args, "-bsf:v"), "hevc_metadata=level=153,hevc_metadata=tick_rate=24,"
                                               + tow_worker.HEVC_METADATA_BSF["hdr10"])

    def test_hevc_metadata_bsf_bare_bsf_last_wins_and_stays_for_audio(self):
        # 不带流说明的 -bsf 在最后：它就是视频原本用的链（之前的 -bsf:v 已被它盖掉）；参数本身留着，音频照旧
        cfg = tow_worker.merge(CFG, {"encoders": {"hevc": {"extra_args": [
            "-bsf:v", "hevc_metadata=level=153", "-bsf", "null"]}}})
        args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/m/o.part", [])
        self.assertEqual(flag(args, "-bsf"), "null")
        self.assertLess(args.index("-bsf"), args.index("-bsf:v"))
        self.assertEqual(args.count("-bsf:v"), 1)
        self.assertEqual(flag(args, "-bsf:v"), "null," + tow_worker.HEVC_METADATA_BSF["hdr10"])
        self.assertFalse([a for a in args if "level=153" in a])

    def test_no_hevc_metadata_bsf_for_other_codecs(self):
        cfg = tow_worker.merge(CFG, {"encoders": {"h264": {"encoder": "h264_mediacodec", "codec_name": "c2.qti.avc.encoder",
                                                           "extra_args": []}}})
        t = copy.deepcopy(SDR_TARGET)
        t["video"].update(codec="h264", profile="high")
        args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(transfer="bt709"), t,
                                            "/m/o.part", [])
        self.assertEqual(flag(args, "-c:v"), "h264_mediacodec")
        self.assertNotIn("-bsf:v", args)

    def test_non_hevc_extra_bsf_untouched(self):
        # 非 HEVC 不加色彩改写，extra_args 里的 -bsf:v 原样留着
        cfg = tow_worker.merge(CFG, {"encoders": {"h264": {"encoder": "h264_mediacodec", "codec_name": "c2.qti.avc.encoder",
                                                           "extra_args": ["-bsf:v", "h264_metadata=level=41"]}}})
        t = copy.deepcopy(SDR_TARGET)
        t["video"].update(codec="h264", profile="high")
        args = tow_worker.build_ffmpeg_args(cfg, "/m/a.mkv", worker_fixture.source_probe(transfer="bt709"), t,
                                            "/m/o.part", [])
        self.assertEqual(args.count("-bsf:v"), 1)
        self.assertEqual(flag(args, "-bsf:v"), "h264_metadata=level=41")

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

    def good_sdr(self):
        s = self.good()
        s["video"].update(profile="Main", level="4.1", width=1920, height=800, pix_fmt="yuv420p",
                          color_transfer="bt709", hdr10=False)
        return s

    def check(self, mutate, color=None):
        s = self.good()
        mutate(s)
        return tow_worker.verify_output(s, TARGET, 120.0, tow_worker.DEFAULT_CONFIG["verify"], color or HDR10_COLOR)

    def check_color(self, target, color, summary=None):
        s = summary or (self.good() if target is TARGET else self.good_sdr())
        return tow_worker.verify_output(s, target, 120.0, tow_worker.DEFAULT_CONFIG["verify"], color)

    def codes(self, problems):
        return [c for c, _ in problems]

    def test_good(self):
        self.assertEqual(self.check(lambda s: None), [])
        self.assertEqual(self.check_color(SDR_TARGET, SDR_COLOR), [])

    def test_each_problem(self):
        cases = [
            lambda s: s["video"].update(codec="h264"),
            lambda s: s["video"].update(profile="Main"),
            lambda s: s["video"].update(level="6.1"),
            lambda s: s["video"].update(level=None),
            lambda s: s["video"].update(width=4096),
            lambda s: s.update(audio=[]),
            lambda s: s["audio"][0].update(codec="ac3"),
            lambda s: s["audio"][0].update(channels=8),
            lambda s: s.update(duration_s=100.0),
        ]
        for i, c in enumerate(cases):
            problems = self.check(c)
            self.assertEqual(self.codes(problems), ["verify_failed"], "case %d" % i)
            self.assertEqual(tow_worker.failure_code(problems), "verify_failed", "case %d" % i)

    def test_sdr_requires_bt709_on_all_three(self):
        for key in ("primaries", "transfer", "matrix"):
            color = dict(SDR_COLOR, **{key: "bt2020nc" if key == "matrix" else "bt2020" if key == "primaries" else "smpte170m"})
            problems = self.check_color(SDR_TARGET, color)
            self.assertEqual(self.codes(problems), ["verify_color_mismatch"], key)

    def test_sdr_tagged_smpte2084_rejected(self):
        # E08、E09：SDR 目标，成品传递特性被写成 smpte2084
        problems = self.check_color(SDR_TARGET, dict(SDR_COLOR, transfer="smpte2084"))
        self.assertEqual(self.codes(problems), ["verify_color_mismatch"])
        self.assertIn("smpte2084", problems[0][1])
        self.assertIn("HDR10", problems[0][1])
        self.assertEqual(tow_worker.failure_code(problems), "verify_color_mismatch")

    def test_hdr10_requires_bt2020_smpte2084_bt2020nc(self):
        for key, wrong in (("primaries", "bt709"), ("transfer", "bt709"), ("matrix", "bt2020c")):
            problems = self.check_color(TARGET, dict(HDR10_COLOR, **{key: wrong}))
            self.assertEqual(self.codes(problems), ["verify_color_mismatch"], key)
        problems = self.check_color(TARGET, dict(HDR10_COLOR, transfer="arib-std-b67"))
        self.assertIn("不是 HDR10", problems[0][1])

    def test_gbr_matrix_rejected_for_any_target(self):
        for target, ok in ((SDR_TARGET, SDR_COLOR), (TARGET, HDR10_COLOR)):
            problems = self.check_color(target, dict(ok, matrix="gbr"))
            self.assertEqual(self.codes(problems), ["verify_color_gbr"])
            self.assertEqual(tow_worker.failure_code(problems), "verify_color_gbr")

    def test_unknown_primaries_rejected_for_any_target(self):
        for target, ok in ((SDR_TARGET, SDR_COLOR), (TARGET, HDR10_COLOR)):
            for prim in ("unknown", "unspecified", None):
                problems = self.check_color(target, dict(ok, primaries=prim))
                self.assertEqual(self.codes(problems), ["verify_color_unknown"], (prim, target["video"]["dynamic_range"]))

    def test_missing_tags_rejected(self):
        problems = self.check_color(SDR_TARGET, {})
        self.assertEqual(self.codes(problems), ["verify_color_unknown", "verify_color_mismatch", "verify_color_mismatch"])
        self.assertTrue(all("缺失" in m for _, m in problems))
        self.assertEqual(self.codes(self.check_color(SDR_TARGET, None))[0], "verify_color_unknown")

    def test_encoder_default_tags(self):
        # 不传色彩参数时 c2.qti.hevc.encoder 写的：原色 unknown、smpte170m、GBR —— 三条都报，错误码取 GBR
        problems = self.check_color(SDR_TARGET, {"primaries": "unknown", "transfer": "smpte170m", "matrix": "gbr"})
        self.assertEqual(self.codes(problems), ["verify_color_gbr", "verify_color_unknown", "verify_color_mismatch"])
        self.assertEqual(tow_worker.failure_code(problems), "verify_color_gbr")
        problems = self.check_color(SDR_TARGET, {"primaries": "unknown", "transfer": "bt709", "matrix": "bt709"})
        self.assertEqual(tow_worker.failure_code(problems), "verify_color_unknown")

    def test_color_code_wins_over_generic(self):
        problems = self.check(lambda s: s["video"].update(level="6.1"), color=dict(HDR10_COLOR, matrix="gbr"))
        self.assertEqual(self.codes(problems), ["verify_failed", "verify_color_gbr"])
        self.assertEqual(tow_worker.failure_code(problems), "verify_color_gbr")
        self.assertEqual(tow_worker.failure_code([]), "verify_failed")

    def test_color_of_reads_ffprobe_fields(self):
        probe = {"streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc", "color_primaries": "bt709",
                              "color_transfer": "bt709", "color_space": "bt709", "color_range": "tv"}]}
        self.assertEqual(tow_worker.color_of(probe), SDR_COLOR)
        self.assertEqual(tow_worker.color_of({"streams": []}), {"primaries": None, "transfer": None, "matrix": None})

    def test_color_of_skips_cover_art(self):
        probe = {"streams": [{"index": 0, "codec_type": "video", "disposition": {"attached_pic": 1}, "color_primaries": "bt709"},
                             {"index": 1, "codec_type": "video", "disposition": {}, "color_primaries": "bt2020",
                              "color_transfer": "smpte2084", "color_space": "bt2020nc"}]}
        self.assertEqual(tow_worker.color_of(probe), HDR10_COLOR)

    def test_each_tag_missing_or_unknown_fails(self):
        # M-774：任意一项缺失、None、unknown 都不合格（两种目标、三项逐项）
        for target, good in ((SDR_TARGET, SDR_COLOR), (TARGET, HDR10_COLOR)):
            for key in good:
                missing = dict(good)
                del missing[key]
                for name, color in (("missing", missing), ("none", dict(good, **{key: None})),
                                    ("unknown", dict(good, **{key: "unknown"}))):
                    codes = self.codes(self.check_color(target, color))
                    self.assertTrue(codes, "%s %s %s" % (target["video"]["dynamic_range"], key, name))
                    self.assertTrue(all(c.startswith("verify_color_") for c in codes), codes)

    def test_duration_tolerance_scales(self):
        s = self.good()
        s["duration_s"] = 10000.0 + 40
        cfg = tow_worker.DEFAULT_CONFIG["verify"]
        self.assertEqual(tow_worker.verify_output(s, TARGET, 10000.0, cfg, HDR10_COLOR), [])
        s["duration_s"] = 10000.0 + 60
        self.assertTrue(tow_worker.verify_output(s, TARGET, 10000.0, cfg, HDR10_COLOR))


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



TH = tow_worker.DEFAULT_CONFIG["throttle"]


def R(b=None, c=None, st=None):
    return {"battery_temp_c": b, "cpu_temp_c": c, "thermal_status": st}


class PlaceWithoutOsLink(unittest.TestCase):
    """Android（Termux）构建的 Python 没有 os.link：写片库（shared）时任务失败、不覆盖；写本机暂存目录照常 rename。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tow-nolink-")
        self.tmp = os.path.join(self.dir, ".x.part")
        self.final = os.path.join(self.dir, "x.mp4")
        with open(self.tmp, "w") as f:
            f.write("new")
        self.saved = os.__dict__.pop("link", None)

    def tearDown(self):
        if self.saved is not None:
            os.link = self.saved
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_shared_output_fails_without_overwrite(self):
        with self.assertRaises(tow_worker.JobFailure) as cm:
            tow_worker.Worker._place(None, self.tmp, self.final, True)
        self.assertEqual((cm.exception.code, cm.exception.retryable), ("internal", False))
        self.assertEqual(os.listdir(self.dir), [], "不留成品、也不留临时文件")

    def test_local_staging_still_works(self):
        self.assertTrue(tow_worker.Worker._place(None, self.tmp, self.final, False))
        self.assertEqual(os.listdir(self.dir), ["x.mp4"])


class Throttle(unittest.TestCase):
    def d(self, prev, **kw):
        return tow_worker.decide_throttle(prev, R(**kw), TH, 95)[0]

    def test_tiers_by_battery(self):
        self.assertEqual(self.d("none", b=35, c=60, st=0), "none")
        self.assertEqual(self.d("none", b=40.5, c=60, st=0), "reduced")
        self.assertEqual(self.d("none", b=43.0, c=60, st=0), "hot")

    def test_cpu_and_status_also_count(self):
        self.assertEqual(self.d("none", b=35, c=78), "reduced")
        self.assertEqual(self.d("none", b=35, c=86), "hot")
        self.assertEqual(self.d("none", b=35, st=1), "reduced")
        self.assertEqual(self.d("none", b=35, st=2), "hot")

    def test_hard_limits_stop(self):
        self.assertEqual(self.d("none", b=35, c=95), "stop")
        self.assertEqual(self.d("reduced", b=35, st=4), "stop")

    def test_reduced_has_hysteresis(self):
        self.assertEqual(self.d("reduced", b=39.5), "reduced", "39.5°C 还没降到 38.5")
        self.assertEqual(self.d("reduced", b=38), "none")
        self.assertEqual(self.d("none", b=39.5), "none")
        self.assertEqual(self.d("hot", b=41), "reduced", "过热解除后按降速档报")

    def test_missing_readings_are_ignored(self):
        self.assertEqual(self.d("none"), "none")
        self.assertEqual(self.d("reduced"), "none")

    def test_no_pause_level_any_more(self):
        # 温控不再暂停 ffmpeg（M-736：MediaCodec 被 SIGSTOP / SIGCONT 后卡死），也就没有 paused 档和占空比
        self.assertNotIn("paused", tow_worker.THROTTLE_LEVELS)
        self.assertFalse(hasattr(tow_worker, "duty_should_run"))
        for k in ("reduce_duty", "duty_period_s", "max_pause_s"):
            self.assertNotIn(k, TH)


class RetryThreads(unittest.TestCase):
    """同一部片因过热被停过：再跑时解码线程按次数减半，不低于 min_threads。"""
    TH = {"retry_threads_halving": True, "min_threads": 1}

    def test_not_stopped_before_keeps_config(self):
        self.assertIsNone(tow_worker.retry_threads({"threads": 4}, self.TH, 0))

    def test_halves_per_thermal_stop(self):
        self.assertEqual(tow_worker.retry_threads({"threads": 4}, self.TH, 1), 2)
        self.assertEqual(tow_worker.retry_threads({"threads": 4}, self.TH, 2), 1)
        self.assertEqual(tow_worker.retry_threads({"threads": 4}, self.TH, 5), 1)
        self.assertEqual(tow_worker.retry_threads({"threads": 4}, dict(self.TH, min_threads=2), 3), 2)

    def test_auto_threads_use_cpu_count(self):
        self.assertEqual(tow_worker.retry_threads({"threads": 0}, self.TH, 1, cpu_count=8), 4)

    def test_can_be_turned_off(self):
        self.assertIsNone(tow_worker.retry_threads({"threads": 4}, dict(self.TH, retry_threads_halving=False), 3))

    def test_source_key_ignores_dispatch_id(self):
        a = {"id": "x.d1", "source": {"path": "/m/a.mkv"}, "output": {"basename": "a - 2160p"}}
        b = {"id": "x.d2", "source": {"path": "/m/a.mkv"}, "output": {"basename": "a - 2160p"}}
        c = {"id": "y.d1", "source": {"path": "/m/b.mkv"}, "output": {"basename": "a - 2160p"}}
        self.assertEqual(tow_worker.source_key(a), tow_worker.source_key(b))
        self.assertNotEqual(tow_worker.source_key(a), tow_worker.source_key(c))


class Sensors(unittest.TestCase):
    def test_dumpsys_battery(self):
        out = "Current Battery Service state:\n  AC powered: true\n  status: 4\n  level: 63\n  temperature: 478\n"
        self.assertEqual(tow_worker.parse_battery(out), {"temp_c": 47.8, "level": 63, "charging": False, "plugged": ["ac"]})

    def test_termux_battery_status(self):
        out = '{"health": "GOOD", "percentage": 81, "plugged": "PLUGGED_AC", "status": "CHARGING", "temperature": 36.4}'
        self.assertEqual(tow_worker.parse_battery(out), {"temp_c": 36.4, "level": 81, "charging": True, "plugged": ["ac"]})

    def test_garbage(self):
        self.assertEqual(tow_worker.parse_battery("nope"), {"temp_c": None, "level": None, "charging": None, "plugged": None})

    def test_ffmpeg_version(self):
        self.assertEqual(tow_worker.parse_ffmpeg_version("ffmpeg version 9.1 Copyright (c) 2000-2026"), "9.1")
        self.assertEqual(tow_worker.parse_ffmpeg_version("ffmpeg version n8.1.2-termux"), "n8.1.2-termux")
        self.assertIsNone(tow_worker.parse_ffmpeg_version(""))


class CpuLimits(unittest.TestCase):
    def test_prefix(self):
        cpu = {"nice": 10, "affinity": "0-6", "nice_cmd": ["nice", "-n"], "taskset_cmd": ["taskset", "-c"]}
        self.assertEqual(tow_worker.launch_prefix(cpu, which=lambda x: "/bin/" + x),
                         (["nice", "-n", "10", "taskset", "-c", "0-6"], []))
        self.assertEqual(tow_worker.launch_prefix(cpu, which=lambda x: None), ([], ["nice", "taskset"]))
        self.assertEqual(tow_worker.launch_prefix({"nice": 0, "affinity": None}), ([], []))

    def test_threads_and_input_args(self):
        cfg = tow_worker.merge(CFG, {"cpu": {"threads": 3}})
        args = tow_worker.build_ffmpeg_args(cfg, "http://h/s", worker_fixture.source_probe(), TARGET, "/t/o.part", [],
                                            ["-reconnect", "1"])
        self.assertEqual(flag(args, "-threads"), "3")
        self.assertLess(args.index("-threads"), args.index("-i"))
        self.assertLess(args.index("-reconnect"), args.index("-i"))
        self.assertNotIn("-threads", tow_worker.build_ffmpeg_args(CFG, "/m/a.mkv", worker_fixture.source_probe(), TARGET, "/o", []))


class Sources(unittest.TestCase):
    def test_resolve(self):
        self.assertEqual(tow_worker.resolve_source({"path": "/m/a.mkv"}), ("path", "/m/a.mkv"))
        self.assertEqual(tow_worker.resolve_source({"uri": "file:///m/A%20B.mkv"}), ("path", "/m/A B.mkv"))
        self.assertEqual(tow_worker.resolve_source({"uri": "http://h/files/v1/x/source"}), ("http", "http://h/files/v1/x/source"))

    def test_external_subtitles_from_listing(self):
        names = ["A (2020).zh.srt", "A (2020).en.ass", "Other.srt"]
        emb, ext, skipped = tow_worker.plan_subtitles({"streams": []}, "/source/A (2020).mkv", "A - 2160p HEVC HDR10",
                                                      "/stage", {"mode": "sidecar_text"}, lambda _d: names)
        self.assertEqual(sorted(e["path"] for e in ext), ["/stage/A - 2160p HEVC HDR10.en.ass", "/stage/A - 2160p HEVC HDR10.zh.srt"])
        self.assertEqual({os.path.basename(e["src"]) for e in ext}, {"A (2020).zh.srt", "A (2020).en.ass"})


if __name__ == "__main__":
    unittest.main()
