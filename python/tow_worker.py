"""手机 worker：在 Termux 里实现转码服务接口 v1（只用 Python 标准库）。

一台手机同时只跑 1 个任务。收到声明式目标规格后自己生成 ffmpeg 命令（hevc_mediacodec，M-707 实测的参数），
写 `<basename>.mp4.part`，本地 ffprobe 校验通过后改名为 `<basename>.mp4`。

运行期保护（都在配置里，见 worker.example.json）：
- 亮屏保活：任务期间执行 keep_awake 的命令（M-707 实测：息屏后编码会停住，只有屏幕常亮能稳定在约 1.7×）；
- 温度：任一传感器到 stop_c（默认 95°C）或 Thermal Status 和开跑时不同，立即停；开跑前要低于 start_max_c；
- 和 mobile-mcp 互斥：mutex.check_cmd 有输出就不接任务；跑的过程中出现就停（preempted，可重试）；
- 手动暂停：state_dir 下有 `paused` 文件就不接新任务。

用法：python tow_worker.py --config ~/.config/tow/worker.json
"""

import argparse
import copy
import glob
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import tow_api

# ---------------------------------------------------------------- 配置

DEFAULT_CONFIG = {
    "instance": "phone",
    "listen": "0.0.0.0",
    "port": 8765,
    "token_file": "~/.config/tow/token",
    "token_env": "TOW_TOKEN",
    "state_dir": "~/.local/state/tow",
    "allowed_roots": [],
    "ffmpeg": ["ffmpeg"],
    "ffprobe": ["ffprobe"],
    "max_queued": 0,
    "encoders": {
        "hevc": {
            "encoder": "hevc_mediacodec",
            # M-707 实测 c2.qti.hevc.encoder.hdr 能出 HEVC Main10 HDR10 level 5.1；SDR 的编码器名未实测
            "codec_name": {"hdr10": "c2.qti.hevc.encoder.hdr", "sdr": "c2.qti.hevc.encoder"},
            # -level:v 的写法：M-707 用的是 h5.1（high tier）
            "level_prefix": "h",
            "tag": "hvc1",
            "extra_args": [],
        }
    },
    "faststart": False,
    "capabilities": {
        "containers": ["mp4"],
        "video": [{
            "codec": "hevc", "profiles": ["main", "main10"], "max_level": "5.1",
            "max_width": 3840, "max_height": 2160, "dynamic_ranges": ["sdr", "hdr10"],
            "rate_controls": ["cbr", "vbr"], "max_bitrate_kbps": 40000,
        }],
        "audio": [{"codec": "aac", "max_channels": 6, "max_bitrate_kbps": 512}],
        "subtitle_modes": ["sidecar_text", "drop"],
    },
    "thermal": {
        "zones_glob": "/sys/class/thermal/thermal_zone*",
        "zone_type_regex": "cpu|gpu",
        "read_cmd": None,
        "status_cmd": None,
        "stop_c": 95.0,
        "start_max_c": 75.0,
        "poll_s": 10.0,
    },
    "mutex": {"check_cmd": None, "poll_s": 15.0, "name": "mobile_mcp_active"},
    "keep_awake": {"start_cmds": [], "loop_cmds": [], "loop_s": 15.0, "stop_cmds": []},
    "space_margin_bytes": 2 * 1024 ** 3,
    "stale_part_age_s": 7200,
    "verify": {"duration_tolerance_s": 2.0, "duration_tolerance_ratio": 0.005},
    "retain_days": 7,
    "health_cache_s": 5.0,
}


def merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(path):
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        cfg = merge(DEFAULT_CONFIG, json.load(f))
    cfg["state_dir"] = os.path.expanduser(cfg["state_dir"])
    if isinstance(cfg["ffmpeg"], str):
        cfg["ffmpeg"] = [cfg["ffmpeg"]]
    if isinstance(cfg["ffprobe"], str):
        cfg["ffprobe"] = [cfg["ffprobe"]]
    return cfg


class JobFailure(Exception):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- 系统探测

def run_cmd(argv, timeout=15):
    """返回 (returncode, stdout)；命令不存在或超时返回 (None, "")。"""
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return None, ""


def read_max_temp_c(tcfg):
    """所有匹配的温度传感器里最高的一个（°C）；读不到返回 None。"""
    values = []
    if tcfg.get("read_cmd"):
        rc, out = run_cmd(tcfg["read_cmd"])
        if rc == 0:
            values = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", out)]
    else:
        pat = re.compile(tcfg.get("zone_type_regex") or ".", re.I)
        for zone in glob.glob(tcfg["zones_glob"]):
            try:
                with open(os.path.join(zone, "type"), encoding="utf-8") as f:
                    ztype = f.read().strip()
                if not pat.search(ztype):
                    continue
                with open(os.path.join(zone, "temp"), encoding="utf-8") as f:
                    values.append(float(f.read().strip()))
            except (OSError, ValueError):
                continue
    values = [v / 1000.0 if abs(v) > 1000 else v for v in values]
    values = [v for v in values if -40 < v < 200]
    return max(values) if values else None


def read_thermal_status(tcfg):
    if not tcfg.get("status_cmd"):
        return None
    rc, out = run_cmd(tcfg["status_cmd"])
    if rc != 0:
        return None
    m = re.search(r"Thermal Status:\s*(\d+)", out)
    return int(m.group(1)) if m else None


def mutex_active(mcfg):
    if not mcfg.get("check_cmd"):
        return False
    rc, out = run_cmd(mcfg["check_cmd"])
    return rc == 0 and bool(out.strip())


class KeepAwake:
    """任务期间保持亮屏 / 唤醒。命令失败只记日志（配置错了不应该让任务直接失败，但日志里要看得到）。"""

    def __init__(self, kcfg):
        self.cfg = kcfg
        self._stop = threading.Event()
        self._thread = None

    def _run_all(self, cmds, what):
        for argv in cmds or []:
            rc, _ = run_cmd(argv, timeout=20)
            if rc != 0:
                tow_api.log("keep_awake %s 命令失败 rc=%s: %s" % (what, rc, argv[0] if argv else ""))

    def start(self):
        self._stop.clear()
        self._run_all(self.cfg.get("start_cmds"), "start")
        if self.cfg.get("loop_cmds"):
            self._thread = threading.Thread(target=self._loop, name="keep-awake", daemon=True)
            self._thread.start()

    def _loop(self):
        while not self._stop.wait(float(self.cfg.get("loop_s", 15))):
            self._run_all(self.cfg.get("loop_cmds"), "loop")

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)
            self._thread = None
        self._run_all(self.cfg.get("stop_cmds"), "stop")


# ---------------------------------------------------------------- ffprobe 结果

GRAPHIC_SUBS = {"hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub", "dvb_subtitle", "dvbsub", "xsub"}
TEXT_SUBS = {"subrip": "srt", "srt": "srt", "ass": "ass", "ssa": "ass", "mov_text": "srt", "webvtt": "srt", "text": "srt"}
EXTERNAL_SUB_EXTS = (".srt", ".ass", ".ssa", ".vtt")


def level_string(codec, level):
    """ffprobe 的整数 level -> "5.1"。HEVC 是 level*30，H.264 是 level*10。"""
    if not isinstance(level, int) or level <= 0:
        return None
    if codec == "hevc":
        return "%g" % round(level / 30.0, 1)
    if codec == "h264":
        return "%g" % (level / 10.0)
    return str(level)


def main_video(streams):
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            return s
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def probe_duration(probe):
    d = _num((probe.get("format") or {}).get("duration"))
    if d is None:
        v = main_video(probe.get("streams") or [])
        d = _num((v or {}).get("duration"))
    return d


def is_hdr10_stream(v):
    return (v or {}).get("color_transfer") == "smpte2084"


def dovi_info(v):
    for sd in (v or {}).get("side_data_list") or []:
        if "dv_profile" in sd:
            return sd
    return None


def summarize(probe, size_bytes):
    """ffprobe JSON -> 接口里的 ProbeSummary。"""
    streams = probe.get("streams") or []
    v = main_video(streams) or {}
    br = _num(v.get("bit_rate"))
    codec = v.get("codec_name") or "unknown"
    return {
        "container": (probe.get("format") or {}).get("format_name") or "unknown",
        "duration_s": probe_duration(probe) or 0.0,
        "size_bytes": int(size_bytes),
        "video": {
            "codec": codec,
            "profile": v.get("profile"),
            "level": level_string(codec, v.get("level")),
            "width": int(v.get("width") or 0),
            "height": int(v.get("height") or 0),
            "pix_fmt": v.get("pix_fmt"),
            "color_transfer": v.get("color_transfer"),
            "hdr10": is_hdr10_stream(v),
            "bitrate_kbps": int(br / 1000) if br else None,
        },
        "audio": [{"codec": s.get("codec_name") or "unknown", "channels": s.get("channels"),
                   "language": (s.get("tags") or {}).get("language")}
                  for s in streams if s.get("codec_type") == "audio"],
    }


# ---------------------------------------------------------------- 规划（纯函数，单测覆盖）

def check_source(probe, target):
    """原片做不到这个目标就抛 JobFailure(unsupported_source)。不做色调映射，也不凭空造 HDR。"""
    v = main_video(probe.get("streams") or [])
    if v is None:
        raise JobFailure("unsupported_source", "原片没有视频流")
    dr = target["video"]["dynamic_range"]
    dv = dovi_info(v)
    if dr == "hdr10":
        if dv and (dv.get("dv_profile") == 5 or dv.get("dv_bl_signal_compatibility_id") == 0):
            raise JobFailure("unsupported_source", "杜比视界 profile 5 没有 HDR10 兼容层，转不出 HDR10")
        if not is_hdr10_stream(v):
            raise JobFailure("unsupported_source", "原片不是 HDR10（color_transfer=%s）" % v.get("color_transfer"))
    else:
        if is_hdr10_stream(v) or v.get("color_transfer") == "arib-std-b67":
            raise JobFailure("unsupported_source", "原片是 HDR，SDR 目标需要色调映射，手机上不做")
    if probe_duration(probe) is None:
        raise JobFailure("unsupported_source", "读不出原片时长")
    return v


def select_audio(streams, languages=None):
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not audios:
        return None
    for lang in languages or []:
        for s in audios:
            if ((s.get("tags") or {}).get("language") or "").lower() == lang.lower():
                return s
    for s in audios:
        if (s.get("disposition") or {}).get("default"):
            return s
    return audios[0]


def _lang(s):
    return ((s.get("tags") or {}).get("language") or "").lower() or None


def plan_subtitles(probe, source_path, basename, out_dir, sub_target, listdir=os.listdir):
    """返回 (embedded, external, skipped)。
    embedded: [{"index", "path", "format", "language"}]  从原片抽出来写外挂
    external: [{"src", "path", "format", "language"}]    原片旁边已有的外挂，复制成成品同名
    skipped:  接口里的 skipped_subtitles
    """
    embedded, external, skipped = [], [], []
    if sub_target["mode"] == "drop":
        return embedded, external, skipped
    wanted = [x.lower() for x in sub_target.get("languages") or []]
    used = set()

    def unique(stem_suffix, ext):
        name = "%s%s.%s" % (basename, stem_suffix, ext)
        n = 2
        while name in used:
            name = "%s%s.%d.%s" % (basename, stem_suffix, n, ext)
            n += 1
        used.add(name)
        return posixpath.join(out_dir, name)

    for s in probe.get("streams") or []:
        if s.get("codec_type") != "subtitle":
            continue
        codec = (s.get("codec_name") or "").lower()
        lang = _lang(s)
        if wanted and (lang or "und") not in wanted:
            skipped.append({"codec": codec or "unknown", "language": lang, "reason": "language_filtered"})
            continue
        if codec in GRAPHIC_SUBS:
            skipped.append({"codec": codec, "language": lang, "reason": "graphic_no_ocr"})
            continue
        fmt = TEXT_SUBS.get(codec)
        if not fmt:
            skipped.append({"codec": codec or "unknown", "language": lang, "reason": "unsupported_codec"})
            continue
        flags = ""
        disp = s.get("disposition") or {}
        if disp.get("forced"):
            flags += ".forced"
        embedded.append({"index": s["index"], "format": fmt, "language": lang,
                         "path": unique(".%s%s" % (lang or "und", flags), fmt)})

    src_dir = posixpath.dirname(source_path)
    src_stem = posixpath.splitext(posixpath.basename(source_path))[0]
    try:
        names = sorted(listdir(src_dir))
    except OSError:
        names = []
    for name in names:
        low = name.lower()
        if not name.startswith(src_stem + ".") or not low.endswith(EXTERNAL_SUB_EXTS):
            continue
        suffix = name[len(src_stem):]                    # 例如 ".zh.srt"
        parts = suffix.strip(".").split(".")
        ext = parts[-1].lower()
        lang = parts[0].lower() if len(parts) > 1 else None
        if wanted and (lang or "und") not in wanted:
            skipped.append({"codec": ext, "language": lang, "reason": "language_filtered"})
            continue
        dst_name = basename + suffix
        if dst_name in used:
            continue
        used.add(dst_name)
        external.append({"src": posixpath.join(src_dir, name), "path": posixpath.join(out_dir, dst_name),
                         "format": "ass" if ext == "ssa" else ext, "language": lang})
    return embedded, external, skipped


def scaled_size(width, height, max_w, max_h):
    """在上限内就返回 None（不缩放）；否则按比例缩到上限内，取偶数。"""
    if width <= max_w and height <= max_h:
        return None
    r = min(max_w / float(width), max_h / float(height))
    return int(width * r) // 2 * 2, int(height * r) // 2 * 2


def build_ffmpeg_args(cfg, source_path, probe, target, part_path, embedded_subs):
    streams = probe.get("streams") or []
    v = main_video(streams)
    a = select_audio(streams, target["audio"].get("languages"))
    vt, at = target["video"], target["audio"]
    enc = cfg["encoders"][vt["codec"]]
    args = list(cfg["ffmpeg"]) + ["-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                                   "-progress", "pipe:1", "-nostats", "-i", source_path,
                                   "-map", "0:%d" % v["index"]]
    if a is not None:
        args += ["-map", "0:%d" % a["index"]]
    args += ["-map_chapters", "-1"]
    size = scaled_size(int(v.get("width") or 0), int(v.get("height") or 0), vt["max_width"], vt["max_height"])
    if size:
        args += ["-vf", "scale=%d:%d" % size]
    codec_name = enc["codec_name"][vt["dynamic_range"]] if isinstance(enc["codec_name"], dict) else enc["codec_name"]
    args += ["-c:v", enc["encoder"], "-codec_name", codec_name,
             "-profile:v", vt["profile"], "-level:v", enc.get("level_prefix", "") + vt["level"],
             "-bitrate_mode", vt["rate_control"], "-b:v", "%dk" % vt["bitrate_kbps"]]
    if enc.get("tag"):
        args += ["-tag:v", enc["tag"]]
    args += list(enc.get("extra_args") or [])
    if a is not None:
        channels = min(int(at["channels"]), int(a.get("channels") or at["channels"]))
        args += ["-c:a", "aac", "-b:a", "%dk" % at["bitrate_kbps"], "-ac", str(channels)]
    if cfg.get("faststart"):
        args += ["-movflags", "+faststart"]
    args += ["-f", "mp4", part_path]
    for sub in embedded_subs:
        args += ["-map", "0:%d" % sub["index"], "-c:s", "copy" if sub["format"] == "ass" else "srt",
                 "-f", sub["format"], sub["path"] + ".part"]
    return args


def estimate_bytes(target, duration_s):
    kbps = target["video"]["bitrate_kbps"] + target["audio"]["bitrate_kbps"]
    return int(kbps * 1000 / 8 * duration_s * 1.05)


def verify_output(summary, target, source_duration, vcfg):
    """成品是否符合目标规格；返回问题列表（空 = 通过）。"""
    problems = []
    vt, at = target["video"], target["audio"]
    v = summary["video"]
    if v["codec"] != vt["codec"]:
        problems.append("视频编码 %s，要 %s" % (v["codec"], vt["codec"]))
    want_profile = {"main10": "main 10", "main": "main", "high": "high"}[vt["profile"]]
    if (v["profile"] or "").lower() != want_profile:
        problems.append("profile %s，要 %s" % (v["profile"], vt["profile"]))
    if v["level"] is None or float(v["level"]) > float(vt["level"]) + 1e-9:
        problems.append("level %s，上限 %s" % (v["level"], vt["level"]))
    if v["width"] <= 0 or v["width"] > vt["max_width"] or v["height"] <= 0 or v["height"] > vt["max_height"]:
        problems.append("分辨率 %dx%d，上限 %dx%d" % (v["width"], v["height"], vt["max_width"], vt["max_height"]))
    if vt["dynamic_range"] == "hdr10" and not v["hdr10"]:
        problems.append("不是 HDR10（color_transfer=%s）" % v["color_transfer"])
    if vt["dynamic_range"] == "sdr" and v["hdr10"]:
        problems.append("要 SDR，成品是 HDR10")
    auds = summary["audio"]
    if not auds:
        problems.append("没有音轨")
    else:
        if auds[0]["codec"] != at["codec"]:
            problems.append("音频编码 %s，要 %s" % (auds[0]["codec"], at["codec"]))
        if (auds[0]["channels"] or 0) > at["channels"]:
            problems.append("声道 %s，上限 %s" % (auds[0]["channels"], at["channels"]))
    tol = max(float(vcfg["duration_tolerance_s"]), float(vcfg["duration_tolerance_ratio"]) * source_duration)
    if abs(summary["duration_s"] - source_duration) > tol:
        problems.append("时长 %.1fs，原片 %.1fs（容差 %.1fs）" % (summary["duration_s"], source_duration, tol))
    return problems


def parse_progress_line(line, state):
    """ffmpeg -progress 的一行 key=value，更新 state（out_time_s / speed / end）。"""
    if "=" not in line:
        return
    k, _, val = line.strip().partition("=")
    if k in ("out_time_us", "out_time_ms"):
        try:
            state["out_time_s"] = max(0.0, int(val) / 1e6)
        except ValueError:
            pass
    elif k == "speed":
        try:
            state["speed"] = float(val.rstrip("x"))
        except ValueError:
            pass
    elif k == "progress" and val == "end":
        state["end"] = True


def within_roots(path, roots):
    real = os.path.realpath(path)
    for root in roots:
        r = os.path.realpath(root)
        if real == r or real.startswith(r.rstrip("/") + "/"):
            return True
    return False


# ---------------------------------------------------------------- worker

class Worker:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        os.makedirs(cfg["state_dir"], exist_ok=True)
        self.state_file = os.path.join(cfg["state_dir"], "jobs.json")
        self.jobs = {}
        self.parts = {}            # job_id -> 本任务创建的 .part 路径（重启后清理用）
        self.cancel_flags = {}
        self.current = None
        self.stopping = False
        self._health_cache = (0.0, None)
        self._load()

    # ---------------------------------------------------------- 持久化

    def _load(self):
        try:
            with open(self.state_file, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as e:
            tow_api.log("状态文件读不了，按空的处理：%r" % e)
            return
        self.jobs = data.get("jobs", {})
        self.parts = data.get("parts", {})
        now = tow_api.utc_now()
        for job in self.jobs.values():
            if job["state"] in ("running", "verifying"):
                self._remove_parts(job["id"])
                job.update(state="failed", updated_at=now, finished_at=now,
                           error={"code": "worker_restarted", "message": "worker 重启，任务中断", "retryable": True})
        self._save()

    def _save(self):
        cutoff = time.time() - float(self.cfg["retain_days"]) * 86400
        for jid in [j["id"] for j in self.jobs.values()
                    if j["state"] in tow_api.TERMINAL_STATES and _ts(j["updated_at"]) < cutoff]:
            self.jobs.pop(jid, None)
            self.parts.pop(jid, None)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"jobs": self.jobs, "parts": self.parts}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)

    def _remove_parts(self, job_id):
        for p in self.parts.pop(job_id, []):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            except OSError as e:
                tow_api.log("删不掉 %s：%r" % (p, e))

    # ---------------------------------------------------------- 健康

    def _ffmpeg_present(self):
        exe = self.cfg["ffmpeg"][0]
        return bool(shutil.which(exe)) or os.path.exists(exe)

    def health(self, force=False):
        """返回 (healthy, accepting, reasons)。读温度、跑 dumpsys 都有代价，缓存 health_cache_s 秒。"""
        with self.lock:
            ts, cached = self._health_cache
            busy = self._full()
        if cached and not force and time.time() - ts < float(self.cfg["health_cache_s"]):
            healthy, accepting, reasons = cached
        else:
            reasons = []
            healthy = True
            if not self._ffmpeg_present():
                healthy = False
                reasons.append("ffmpeg_missing")
            for root in self.cfg["allowed_roots"]:
                try:
                    os.listdir(root)
                except OSError:
                    healthy = False
                    reasons.append("root_unavailable:%s" % root)
            if not self.cfg["allowed_roots"]:
                healthy = False
                reasons.append("no_allowed_roots")
            accepting = healthy
            if os.path.exists(os.path.join(self.cfg["state_dir"], "paused")):
                accepting = False
                reasons.append("paused")
            temp = read_max_temp_c(self.cfg["thermal"])
            if temp is not None and temp >= float(self.cfg["thermal"]["start_max_c"]):
                accepting = False
                reasons.append("thermal:%.0fC" % temp)
            status = read_thermal_status(self.cfg["thermal"])
            if status not in (None, 0):
                accepting = False
                reasons.append("thermal_status:%d" % status)
            if mutex_active(self.cfg["mutex"]):
                accepting = False
                reasons.append(self.cfg["mutex"].get("name") or "mutex_active")
            with self.lock:
                self._health_cache = (time.time(), (healthy, accepting, list(reasons)))
        reasons = list(reasons)
        if busy:
            accepting = False
            reasons.append("busy")
        return healthy, accepting, reasons

    def _queued_count(self):
        return sum(1 for j in self.jobs.values() if j["state"] == "queued")

    def _full(self):
        """1 个在跑 + max_queued 个排队就满了。"""
        active = (1 if self.current else 0) + self._queued_count()
        return active >= 1 + int(self.cfg["max_queued"])

    # ---------------------------------------------------------- 接口

    def capabilities(self):
        healthy, accepting, reasons = self.health()
        caps = copy.deepcopy(self.cfg["capabilities"])
        with self.lock:
            running = 1 if self.current else 0
            queued = self._queued_count()
        caps.update({
            "api_version": tow_api.API_VERSION,
            "implementation": "tow-worker",
            "instance": self.cfg["instance"],
            "healthy": healthy,
            "accepting": accepting,
            "health_reasons": reasons,
            "max_concurrency": 1,
            "running": running,
            "queued": queued,
        })
        return caps

    def submit(self, request):
        with self.lock:
            existing = self.jobs.get(request["id"])
            if existing is not None:
                if tow_api.same_request(existing["request"], request):
                    return 200, copy.deepcopy(existing)
                raise tow_api.ApiError(409, "id_conflict", "id 已被另一份请求占用")
        reason = tow_api.target_unsupported_reason(request["target"], self.cfg["capabilities"])
        if reason:
            raise tow_api.ApiError(422, "unsupported_target", reason)
        if request["target"]["video"]["codec"] not in self.cfg["encoders"]:
            raise tow_api.ApiError(422, "unsupported_target", "没有配置 %s 编码器" % request["target"]["video"]["codec"])
        out_dir = request["output"].get("directory") or posixpath.dirname(request["source"]["path"])
        for p in (request["source"]["path"], out_dir):
            if not within_roots(p, self.cfg["allowed_roots"]):
                raise tow_api.ApiError(400, "path_not_allowed", "路径不在允许的目录内：%s" % p)
        healthy, accepting, reasons = self.health()
        if not accepting:
            raise tow_api.ApiError(503, "busy" if healthy else "unhealthy", "现在不接任务：%s" % ", ".join(reasons), True)
        with self.lock:
            if request["id"] in self.jobs:  # 并发提交同一个 id
                return self.submit(request)
            if self._full():
                raise tow_api.ApiError(503, "busy", "正在跑别的任务", True)
            job = tow_api.new_job(copy.deepcopy(request), assigned_to=self.cfg["instance"])
            self.jobs[job["id"]] = job
            self._save()
            self.wake.notify_all()
            return 202, copy.deepcopy(job)

    def get_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def cancel_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            if job["state"] == "queued":
                self._finish(job, "cancelled", {"code": "cancelled", "message": "调用方取消", "retryable": False})
            elif job["state"] in ("running", "verifying"):
                self.cancel_flags[job_id] = True
        # 运行中的任务：等执行线程把 ffmpeg 停掉、删完 .part
        deadline = time.time() + 30
        while time.time() < deadline:
            with self.lock:
                if job["state"] in tow_api.TERMINAL_STATES:
                    return copy.deepcopy(job)
            time.sleep(0.05)
        with self.lock:
            return copy.deepcopy(job)

    # ---------------------------------------------------------- 执行

    def _finish(self, job, state, error=None, result=None):
        now = tow_api.utc_now()
        job["state"] = state
        job["updated_at"] = now
        job["finished_at"] = now
        job["error"] = error
        job["result"] = result
        if state == "succeeded":
            job["progress"]["percent"] = 100.0
            job["progress"]["eta_s"] = 0.0
        self._save()

    def run_forever(self):
        while True:
            with self.lock:
                while not self.stopping and not any(j["state"] == "queued" for j in self.jobs.values()):
                    self.wake.wait(timeout=5)
                if self.stopping:
                    return
                job = min((j for j in self.jobs.values() if j["state"] == "queued"),
                          key=lambda j: (-int(j["request"].get("priority", 0)), j["created_at"]))
                self.current = job["id"]
                job["state"] = "running"
                job["started_at"] = job["updated_at"] = tow_api.utc_now()
                job["attempts"] += 1
                self._save()
            try:
                self._run(job)
            except Cancelled:
                with self.lock:
                    self._remove_parts(job["id"])
                    self._finish(job, "cancelled", {"code": "cancelled", "message": "调用方取消", "retryable": False})
            except JobFailure as e:
                with self.lock:
                    self._remove_parts(job["id"])
                    self._finish(job, "failed", {"code": e.code, "message": e.message, "retryable": e.retryable})
                tow_api.log("任务 %s 失败：%s %s" % (job["id"], e.code, e.message))
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    self._remove_parts(job["id"])
                    self._finish(job, "failed", {"code": "internal", "message": repr(e)[:500], "retryable": True})
                tow_api.log("任务 %s 内部错误：%r" % (job["id"], e))
            finally:
                with self.lock:
                    self.current = None
                    self.cancel_flags.pop(job["id"], None)
                    self._health_cache = (0.0, None)

    def _check_cancel(self, job_id):
        with self.lock:
            if self.cancel_flags.get(job_id):
                raise Cancelled()

    def _track_part(self, job_id, path):
        with self.lock:
            self.parts.setdefault(job_id, [])
            if path not in self.parts[job_id]:
                self.parts[job_id].append(path)
            self._save()

    def _probe(self, path):
        argv = list(self.cfg["ffprobe"]) + ["-v", "error", "-show_format", "-show_streams", "-of", "json", path]
        try:
            p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise JobFailure("ffmpeg_failed", "ffprobe 跑不起来：%r" % e, True)
        if p.returncode != 0:
            return None
        try:
            return json.loads(p.stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return None

    def _run(self, job):
        req = job["request"]
        target = req["target"]
        src = req["source"]["path"]
        out_dir = req["output"].get("directory") or posixpath.dirname(src)
        basename = req["output"]["basename"]
        final = posixpath.join(out_dir, basename + ".mp4")
        part = final + ".part"

        if not os.path.isfile(src):
            raise JobFailure("source_missing", "原片不存在：%s" % src)
        size = os.path.getsize(src)
        if req["source"].get("size_bytes") is not None and int(req["source"]["size_bytes"]) != size:
            raise JobFailure("source_changed", "原片大小 %d，提交时是 %d" % (size, req["source"]["size_bytes"]))
        if not os.path.isdir(out_dir):
            raise JobFailure("path_not_allowed", "输出目录不存在：%s" % out_dir)
        if os.path.exists(final):
            raise JobFailure("output_exists", "成品已存在：%s" % final)
        self._claim_part(job["id"], part)

        probe = self._probe(src)
        if probe is None:
            raise JobFailure("unsupported_source", "ffprobe 读不了原片")
        check_source(probe, target)
        duration = probe_duration(probe)
        need = estimate_bytes(target, duration) + int(self.cfg["space_margin_bytes"])
        free = shutil.disk_usage(out_dir).free
        if free < need:
            raise JobFailure("no_space", "输出目录剩 %d 字节，估计要 %d" % (free, need), True)

        embedded, external, skipped = plan_subtitles(probe, src, basename, out_dir, target["subtitles"])
        for sub in embedded:
            self._track_part(job["id"], sub["path"] + ".part")
        args = build_ffmpeg_args(self.cfg, src, probe, target, part, embedded)

        awake = KeepAwake(self.cfg["keep_awake"])
        awake.start()
        try:
            self._encode(job, args, duration)
        finally:
            awake.stop()

        # 校验
        with self.lock:
            job["state"] = "verifying"
            job["updated_at"] = tow_api.utc_now()
            self._save()
        self._check_cancel(job["id"])
        out_probe = self._probe(part)
        if out_probe is None:
            raise JobFailure("verify_failed", "ffprobe 读不了成品", True)
        summary = summarize(out_probe, os.path.getsize(part))
        problems = verify_output(summary, target, duration, self.cfg["verify"])
        if problems:
            raise JobFailure("verify_failed", "; ".join(problems), True)

        sidecars = []
        for sub in embedded:
            sp = sub["path"] + ".part"
            if not os.path.exists(sp) or os.path.getsize(sp) == 0:
                skipped.append({"codec": "embedded", "language": sub["language"], "reason": "unsupported_codec"})
                continue
            if self._place(sp, sub["path"]):
                sidecars.append({"path": sub["path"], "language": sub["language"], "format": sub["format"], "origin": "embedded"})
        for ext in external:
            tmp = ext["path"] + ".part"
            self._track_part(job["id"], tmp)
            shutil.copyfile(ext["src"], tmp)
            if self._place(tmp, ext["path"]):
                sidecars.append({"path": ext["path"], "language": ext["language"], "format": ext["format"], "origin": "external"})

        self._check_cancel(job["id"])
        with self.lock:
            if os.path.exists(final):
                raise JobFailure("output_exists", "成品在校验期间出现了：%s" % final)
            os.replace(part, final)
            self.parts.pop(job["id"], None)
            summary["size_bytes"] = os.path.getsize(final)
            self._finish(job, "succeeded", None, {
                "path": final, "size_bytes": summary["size_bytes"], "sidecars": sidecars,
                "skipped_subtitles": skipped, "probe": summary,
            })
        tow_api.log("任务 %s 完成：%s" % (job["id"], final))

    def _place(self, tmp, final):
        """外挂字幕改名；同名文件已存在（例如人工放的 .zh.srt）就不覆盖。"""
        if os.path.exists(final):
            os.remove(tmp)
            return False
        os.replace(tmp, final)
        return True

    def _claim_part(self, job_id, part):
        if os.path.exists(part):
            age = time.time() - os.path.getmtime(part)
            if age < float(self.cfg["stale_part_age_s"]):
                raise JobFailure("output_busy", "%s 正在被写（%d 秒前还在变）" % (part, age), True)
            tow_api.log("删除过期的 %s（%d 秒没动）" % (part, age))
            os.remove(part)
        try:
            fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
        except FileExistsError:
            raise JobFailure("output_busy", "%s 正在被写" % part, True)
        self._track_part(job_id, part)

    def _encode(self, job, args, duration):
        tcfg, mcfg = self.cfg["thermal"], self.cfg["mutex"]
        baseline_status = read_thermal_status(tcfg)
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        progress = {"out_time_s": 0.0, "speed": None, "end": False}
        stderr_tail = []

        def read_stdout():
            for raw in proc.stdout:
                parse_progress_line(raw.decode("utf-8", "replace"), progress)

        def read_stderr():
            for raw in proc.stderr:
                stderr_tail.append(raw.decode("utf-8", "replace").rstrip())
                del stderr_tail[:-20]

        readers = [threading.Thread(target=read_stdout, daemon=True), threading.Thread(target=read_stderr, daemon=True)]
        for t in readers:
            t.start()
        next_thermal = next_mutex = 0.0
        stop_reason = None
        try:
            while proc.poll() is None:
                now = time.time()
                with self.lock:
                    cancelled = bool(self.cancel_flags.get(job["id"]))
                    out_t = progress["out_time_s"]
                    job["progress"] = {
                        "percent": round(min(100.0, 100.0 * out_t / duration), 1) if duration else None,
                        "speed": progress["speed"],
                        "out_time_s": round(out_t, 1),
                        "eta_s": round((duration - out_t) / progress["speed"], 0)
                        if progress["speed"] and duration and duration > out_t else None,
                    }
                    job["updated_at"] = tow_api.utc_now()
                if cancelled:
                    stop_reason = "cancel"
                    break
                if now >= next_thermal:
                    next_thermal = now + float(tcfg["poll_s"])
                    temp = read_max_temp_c(tcfg)
                    if temp is not None and temp >= float(tcfg["stop_c"]):
                        stop_reason = JobFailure("thermal", "温度 %.1f°C 到上限 %.0f°C，已停止" % (temp, float(tcfg["stop_c"])), True)
                        break
                    st = read_thermal_status(tcfg)
                    if st is not None and baseline_status is not None and st != baseline_status:
                        stop_reason = JobFailure("thermal", "Thermal Status 从 %d 变成 %d，已停止" % (baseline_status, st), True)
                        break
                if now >= next_mutex:
                    next_mutex = now + float(mcfg["poll_s"])
                    if mutex_active(mcfg):
                        stop_reason = JobFailure("preempted", "%s：让位，已停止" % (mcfg.get("name") or "mutex"), True)
                        break
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                _terminate(proc)
            for t in readers:
                t.join(timeout=5)
        if stop_reason == "cancel":
            raise Cancelled()
        if isinstance(stop_reason, JobFailure):
            raise stop_reason
        if proc.returncode != 0:
            raise JobFailure("ffmpeg_failed", "ffmpeg 退出码 %s：%s" % (proc.returncode, " | ".join(stderr_tail[-5:])[:800]), True)
        self._check_cancel(job["id"])


def _terminate(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError):
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            proc.kill()
        proc.wait(timeout=10)


def _ts(s):
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except (TypeError, ValueError):
        return 0.0


def start(cfg, tokens=None):
    """起 worker 和 HTTP 服务，返回 (worker, server)。测试和 main 共用。"""
    worker = Worker(cfg)
    threading.Thread(target=worker.run_forever, name="tow-runner", daemon=True).start()
    if tokens is None:
        tokens = [tow_api.read_token(cfg.get("token_file"), cfg.get("token_env"))]
    srv = tow_api.start_server(worker, cfg["listen"], int(cfg["port"]), tokens)
    return worker, srv


def main(argv=None):
    ap = argparse.ArgumentParser(description="转码服务接口 v1：手机 worker")
    ap.add_argument("--config", default="~/.config/tow/worker.json")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    worker, srv = start(cfg)
    tow_api.log("tow-worker %s 监听 %s:%d，允许目录 %s" % (cfg["instance"], cfg["listen"], srv.server_address[1], cfg["allowed_roots"]))
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    tow_api.log("收到退出信号")
    with worker.lock:
        worker.stopping = True
        if worker.current:
            worker.cancel_flags[worker.current] = True
        worker.wake.notify_all()
    srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
