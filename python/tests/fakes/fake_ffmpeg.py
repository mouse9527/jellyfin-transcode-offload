"""假 ffmpeg：fake_ffmpeg.py <ctl.json> <ffmpeg 参数...>

读输入文件（或 http URL）里的假 ffprobe JSON，按参数（-profile:v、-level:v、-vf scale、-ac、-f）写出假成品，
-progress pipe:1 的进度打到 stdout。ctl.json 控制：seconds（总时长）、exit（退出码）、
level_override（成品 level 整数）、duration_delta（成品时长偏差）、slow_seconds（输入路径含 slow 时）、
stall_after_s（跑这么多秒后卡死：进度不再前进、也不退出，模拟 MediaCodec 卡住）、
color_override（编码器写出的色彩标记，例如 {"color_transfer": "smpte2084"}，模拟编码器不按参数写；M-775 E08/E09、M-777）、
bsf_noop（为真时 -bsf:v hevc_metadata 不起作用，模拟码流过滤器接在 hevc_mediacodec 后面没生效）。
编码器写的色彩标记按 -color_primaries / -color_trc / -colorspace / -color_range 来；没给参数时模拟 c2.qti.hevc.encoder
自己定的结果：原色 unknown、传递特性 smpte170m、矩阵 gbr。之后再套 color_override，最后按 -bsf:v hevc_metadata=... 改写
（可以是逗号分隔的链，按顺序套；H.273 码点换成 ffprobe 的名字，level=<整数> 改成品 level；只认测试用到的码点，别的直接报错退出）。
每次调用把参数追加到 ctl.json 同目录的 ffmpeg_calls.jsonl。
"""
import json
import os
import sys
import time

ctl_path = sys.argv[1]
args = sys.argv[2:]
if "-version" in args:
    print("ffmpeg version 9.1-fake Copyright (c) 2000-2026 the FFmpeg developers")
    sys.exit(0)
if "-encoders" in args:
    try:
        with open(ctl_path, encoding="utf-8") as f:
            _ctl = json.load(f)
    except (OSError, ValueError):
        _ctl = {}
    print("Encoders:\n V..... = Video\n ------")
    if not _ctl.get("no_mediacodec"):
        print(" V....D hevc_mediacodec       MediaCodec HEVC encoder (codec hevc)")
    print(" A....D aac                  AAC (Advanced Audio Coding)")
    sys.exit(0)
try:
    with open(ctl_path, encoding="utf-8") as f:
        ctl = json.load(f)
except OSError:
    ctl = {}
with open(os.path.join(os.path.dirname(ctl_path), "ffmpeg_calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")


def arg(name, default=None):
    return args[args.index(name) + 1] if name in args else default


src = arg("-i")
if src.startswith("http://") or src.startswith("https://"):
    import urllib.request
    with urllib.request.urlopen(src, timeout=10) as r:
        raw = r.read()
else:
    with open(src, "rb") as f:
        raw = f.read()
src_probe = json.loads(raw[len(b"FAKEPROBE:"):].decode("utf-8"))
v = next(s for s in src_probe["streams"] if s["codec_type"] == "video")
duration = float(src_probe["format"]["duration"])

outputs = []
i = 0
while i < len(args):
    if args[i] == "-f":
        outputs.append((args[i + 1], args[i + 2]))
        i += 3
    else:
        i += 1

slow = "slow" in src or any("slow" in path for _, path in outputs)
total = float(ctl.get("slow_seconds", 30)) if slow else float(ctl.get("seconds", 0.3))
steps = max(1, int(total / 0.05))
stall_after = ctl.get("stall_after_s")
t_start = time.time()
for n in range(steps):
    if stall_after is not None and time.time() - t_start >= float(stall_after):
        stuck = duration * n / steps
        while True:                    # 卡死：进度行照打，但 out_time 不动；等 worker 来杀
            sys.stdout.write("out_time_us=%d\nspeed=0.00x\nprogress=continue\n" % int(stuck * 1e6))
            sys.stdout.flush()
            time.sleep(0.1)
    t = duration * (n + 1) / steps
    sys.stdout.write("out_time_us=%d\nspeed=1.70x\nprogress=continue\n" % int(t * 1e6))
    sys.stdout.flush()
    time.sleep(total / steps)

if int(ctl.get("exit", 0)) != 0:
    print("Error: fake encoder failure", file=sys.stderr)
    sys.exit(int(ctl["exit"]))

w, h = v["width"], v["height"]
vf = arg("-vf")
if vf and vf.startswith("scale="):
    w, h = (int(x) for x in vf[len("scale="):].split(":")[:2])
level = arg("-level:v", "5.1").lstrip("hm")
profile = arg("-profile:v")
color = {"color_primaries": arg("-color_primaries", "unknown"), "color_transfer": arg("-color_trc", "smpte170m"),
         "color_space": arg("-colorspace", "gbr"), "color_range": arg("-color_range", "tv")}
color.update(ctl.get("color_override") or {})
H273 = {
    "colour_primaries": ("color_primaries", {"1": "bt709", "9": "bt2020"}),
    "transfer_characteristics": ("color_transfer", {"1": "bt709", "16": "smpte2084"}),
    "matrix_coefficients": ("color_space", {"1": "bt709", "9": "bt2020nc"}),
    "video_full_range_flag": ("color_range", {"0": "tv", "1": "pc"}),
}
bsf = [args[i + 1] for i, a in enumerate(args) if a == "-bsf:v"][-1:]   # 和 ffmpeg 一样，同名参数以最后一次为准
bsf = bsf[0] if bsf else None
bsf_level = None
if bsf and not ctl.get("bsf_noop"):
    for part in bsf.split(","):                    # 过滤器链：按顺序套，后面的覆盖前面的同名字段
        name, _, opts = part.partition("=")
        if name != "hevc_metadata":
            print("Error: fake ffmpeg only knows hevc_metadata, got %s" % name, file=sys.stderr)
            sys.exit(1)
        for kv in filter(None, opts.split(":")):
            key, _, value = kv.partition("=")
            if key == "level":                     # general_level_idc，例如 153 = 5.1
                bsf_level = int(value)
                continue
            field, names = H273[key]
            color[field] = names[value]
out_probe = {
    "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": str(duration + float(ctl.get("duration_delta", 0)))},
    "streams": [
        {"index": 0, "codec_type": "video", "codec_name": "hevc",
         "profile": "Main 10" if profile == "main10" else "Main",
         "level": int(ctl.get("level_override", bsf_level if bsf_level is not None else round(float(level) * 30))),
         "width": w, "height": h, "pix_fmt": "yuv420p10le" if profile == "main10" else "yuv420p",
         "bit_rate": "35000000", "disposition": {}, **color},
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": int(arg("-ac", "2")),
         "tags": {"language": "chi"}},
    ],
}
for fmt, path in outputs:
    with open(path, "wb") as f:
        if fmt == "mp4":
            f.write(b"FAKEPROBE:" + json.dumps(out_probe).encode("utf-8"))
        else:
            f.write(b"1\n00:00:01,000 --> 00:00:02,000\nhello\n")
sys.stdout.write("progress=end\n")
