"""手机 worker：在 Termux 里实现转码服务接口 v1（只用 Python 标准库）。

一台手机同时只跑 1 个任务。收到声明式目标规格后自己生成 ffmpeg 命令（hevc_mediacodec，M-707 / M-728 实测的参数），
写 `<basename>.mp4.part`，本地 ffprobe 校验通过后改名为 `<basename>.mp4`。

存储后端（可替换，capabilities.storage 里声明）：
- path：原片和成品都是本地路径（allowed_roots 内），给将来能挂载 NAS 的机器用；
- http：原片从调度服务的 HTTP 源读（ffmpeg 直接读 URL，支持 Range），成品写在本机 staging_dir，
  校验通过后按存储协议（tow_files）上传，由调度服务写进 NAS。小米 14 内核没有 NFS/SMB 客户端（M-728），走这个。

运行期保护（都在配置里，见 worker.example.json）：
- 保活钩子：任务期间执行 keep_awake 的命令（M-707 实测：息屏后编码会停住）；具体用什么命令部署前另批，默认不执行；
- CPU 限制：cpu.threads（ffmpeg 解码线程）、cpu.nice、cpu.affinity（taskset 绑核），都可配置；
- 温控（以电池温度为主，同时看 CPU 温度和 Thermal Status）：**不暂停 ffmpeg**（M-736 实测 hevc_mediacodec 被 SIGSTOP / SIGCONT
  十来次后卡死不恢复）。超过 reduce 档只上报 reduced、不接新任务；超过 pause 档持续 hot_confirm_s，或到硬上限
  （CPU stop_c、Thermal Status ≥ status_stop）就停止任务（thermal，可重试，调度服务重新排队；手机凉下来之前不接任务）。
  同一部片因过热被停过的，再派到这台手机时解码线程减半（retry_threads_halving）。设备状态在 capabilities.device 和进度里报；
- 看门狗：ffmpeg 进度 watchdog.stall_s 秒不动就判卡死，停止任务（stalled，可重试）；
- 和 mobile-mcp 互斥：mutex.check_cmd 有输出就不接任务；跑的过程中出现就停（preempted，可重试）；
- 手动暂停：state_dir 下有 `paused` 文件就不接新任务；
- 设备读数（device）：source=local 时自己读（电池、温度传感器、Thermal Status）；source=push 时不读本机，
  由调度服务从 phone-metrics 取来推给本机（POST /v1/device），不需要 root。每份读数有一个截止点
  （收到时刻 + stale_s − 源端读数的年龄），过了截止点没有新读数就是「读数过期」：不接任务，正在跑的任务中止（device_stale，可重试）。
  冷启动还没有读数时不接任务（device_unknown）；
- 电量规则（device.min_level_start / min_level_stop / require_plugged）：插电（ac 或 usb 供电，不看电流方向）且电量 ≥ start 才接任务；
  跑的过程中电量 ≤ stop 就中止（battery_low，可重试）；拔电不中止正在跑的任务，只是不接新任务。

用法：python tow_worker.py --config ~/.config/tow/worker.json
"""

import argparse
import calendar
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

from urllib.parse import unquote, urlsplit

import tow_api
import tow_files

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
    # 电池：read_cmd 的输出可以是 termux-battery-status 的 JSON 或 dumpsys battery 的文本；
    # 没配 read_cmd 时读 sysfs_dir（temp 是 0.1°C、capacity、status）
    "battery": {"read_cmd": None, "sysfs_dir": "/sys/class/power_supply/battery", "required": True},
    # 设备读数的来源和电量规则（见文件头）。默认 local、不启用电量规则，和旧版行为一致；手机部署时配 push + 60/30 + require_plugged
    "device": {
        "source": "local",           # local：本机读；push：只用调度服务推来的读数（POST /v1/device）
        "stale_s": 90.0,             # 读数从源端采集起超过这么久没有新的就算过期
        "min_level_start": None,     # 电量 ≥ 这个值才接任务（None = 不看）
        "min_level_stop": None,      # 跑的过程中电量 ≤ 这个值就中止（None = 不看）
        "require_plugged": False,    # 插电（ac / usb）才接任务
    },
    # 温控档位（°C）。Owner 2026-12-10：温控以电池温度为准；电池长时间高于 45°C 会停充（M-707 实测 47.8°C 停充）
    # *_pause_c / status_pause 沿用旧名字，现在的意思是「过热：持续 hot_confirm_s 就停止任务、交回重排」，不再暂停 ffmpeg。
    # 旧配置里的 reduce_duty / duty_period_s / max_pause_s 不再使用（留着也不报错）。
    "throttle": {
        "battery_reduce_c": 40.0, "battery_pause_c": 43.0, "battery_resume_c": 38.5,
        "cpu_reduce_c": 75.0, "cpu_pause_c": 85.0, "cpu_resume_c": 70.0,
        "status_reduce": 1, "status_pause": 2, "status_stop": 4,
        "hot_confirm_s": 30.0,
        "retry_threads_halving": True, "min_threads": 1,
    },
    # ffmpeg 进度（out_time）stall_s 秒不动就判卡死、停止任务（stalled，可重试）；0 = 不看
    "watchdog": {"stall_s": 300.0},
    "cpu": {"threads": 0, "nice": 10, "affinity": None, "nice_cmd": ["nice", "-n"], "taskset_cmd": ["taskset", "-c"]},
    "storage": {
        "http": False,
        "staging_dir": "~/.local/state/tow/staging",
        "upload_retries": 3,
        "upload_timeout_s": 120.0,
        "http_input_args": ["-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "30"],
    },
    "encoder_check": True,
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
    cfg["storage"]["staging_dir"] = os.path.expanduser(cfg["storage"]["staging_dir"])
    if isinstance(cfg["ffmpeg"], str):
        cfg["ffmpeg"] = [cfg["ffmpeg"]]
    if isinstance(cfg["ffprobe"], str):
        cfg["ffprobe"] = [cfg["ffprobe"]]
    return cfg


def _remove_quiet(p):
    try:
        os.remove(p)
    except OSError:
        pass


# 成品的色彩标记（M-775）。ffmpeg 参数名 / ffprobe 字段名：原色 color_primaries，传递特性 color_trc / color_transfer，
# 矩阵 colorspace / color_space，范围 color_range。HDR10 不写范围，和 M-707 实测时一样由编码器定。
COLOR_ARGS = {
    "sdr": ("-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"),
    "hdr10": ("-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"),
}
COLOR_WANT = {
    "sdr": {"primaries": "bt709", "transfer": "bt709", "matrix": "bt709"},
    "hdr10": {"primaries": "bt2020", "transfer": "smpte2084", "matrix": "bt2020nc"},
}
# HEVC 成品的 VUI 色彩字段用码流过滤器同一趟改写成目标值（M-777）：c2.qti.hevc.encoder 在 main10 SDR 下会随机忽略
# -color_trc，把 VUI 的传递特性写成 smpte2084（M-747 实测 12 次错 5 次），原色、矩阵、范围一直是对的。
# -color_* 参数照写（写 mp4 的 colr），这里只管码流里的 VUI。数值是 H.273 码点：1 = bt709，9 = bt2020 / bt2020nc，
# 16 = smpte2084（PQ）。HDR10 不写范围，和 COLOR_ARGS 一样。只改 VPS/SPS，不碰 SEI（MDCV、CLL）。
HEVC_METADATA_BSF = {
    "sdr": "hevc_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0",
    "hdr10": "hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9",
}
# 成品校验不过的错误码：verify_failed 是规格问题（编码、profile、level、分辨率、音频、时长）；
# 色彩标记问题细分成 verify_color_gbr（矩阵 GBR）、verify_color_unknown（原色 unknown / 缺失）、
# verify_color_mismatch（三项里有和目标不一致的，比如 SDR 目标被标成 smpte2084）。都可以重试。
VERIFY_FAILED = "verify_failed"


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


PLUG_SOURCES = ("ac", "usb", "wireless", "dock")


def parse_battery(text):
    """termux-battery-status 的 JSON 或 dumpsys battery 的文本 -> {"temp_c", "level", "charging", "plugged"}（读不到的为 None）。
    plugged 是供电来源列表（ac / usb / wireless / dock），空列表 = 没插电。"""
    out = {"temp_c": None, "level": None, "charging": None, "plugged": None}
    text = text or ""
    try:
        d = json.loads(text)
    except ValueError:
        d = None
    if isinstance(d, dict):
        t = d.get("temperature")
        out["temp_c"] = float(t) if isinstance(t, (int, float)) else None
        lvl = d.get("percentage")
        out["level"] = int(lvl) if isinstance(lvl, (int, float)) else None
        st = str(d.get("status") or "").upper()
        out["charging"] = st in ("CHARGING", "FULL") if st else None
        pl = str(d.get("plugged") or "").upper()
        if pl:
            out["plugged"] = [x for x in PLUG_SOURCES if pl == "PLUGGED_" + x.upper()]
        return out
    m = re.search(r"^\s*temperature:\s*(-?\d+)", text, re.M)
    if m:
        out["temp_c"] = int(m.group(1)) / 10.0          # dumpsys 是 0.1°C
    m = re.search(r"^\s*level:\s*(\d+)", text, re.M)
    if m:
        out["level"] = int(m.group(1))
    m = re.search(r"^\s*status:\s*(\d+)", text, re.M)
    if m:
        out["charging"] = int(m.group(1)) in (2, 5)       # BatteryManager: 2 充电中、5 已充满；4 = 插着但没在充（例如过热停充）
    powered = {k.lower(): v == "true" for k, v in re.findall(r"^\s*(AC|USB|Wireless|Dock) powered:\s*(true|false)", text, re.M)}
    if powered:
        out["plugged"] = [x for x in PLUG_SOURCES if powered.get(x)]
    return out


def read_battery(bcfg):
    if bcfg.get("read_cmd"):
        rc, out = run_cmd(bcfg["read_cmd"])
        return parse_battery(out) if rc == 0 else {"temp_c": None, "level": None, "charging": None, "plugged": None}
    res = {"temp_c": None, "level": None, "charging": None, "plugged": None}
    d = bcfg.get("sysfs_dir")
    if not d:
        return res

    def rd(name):
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return None
    t, c, st = rd("temp"), rd("capacity"), rd("status")
    try:
        res["temp_c"] = int(t) / 10.0 if t is not None else None
    except ValueError:
        pass
    try:
        res["level"] = int(c) if c is not None else None
    except ValueError:
        pass
    if st:
        res["charging"] = st.lower() in ("charging", "full")
    return res


THROTTLE_LEVELS = ("none", "reduced")


def decide_throttle(prev, readings, t, stop_c):
    """温控判断（纯函数）。readings: battery_temp_c / cpu_temp_c / thermal_status（可为 None）。
    返回 (结论, 原因)，结论是：
    - stop：到硬上限，马上停止任务；
    - hot：到「过热」档（*_pause_c / status_pause），持续 hot_confirm_s 就停止任务、交回重排；
    - reduced：到降速档，只上报、不接新任务，不动 ffmpeg；降到 resume 以下才回到 none（滞回，免得来回跳）；
    - none。
    不再暂停 ffmpeg：M-736 实测 hevc_mediacodec + ffmpeg 9.1 被 SIGSTOP / SIGCONT 十来个周期后卡死不恢复。"""
    b, c, st = readings.get("battery_temp_c"), readings.get("cpu_temp_c"), readings.get("thermal_status")

    def ge(v, k):
        return v is not None and v >= float(t[k])

    if c is not None and c >= float(stop_c):
        return "stop", "CPU %.1f°C 到硬上限 %.0f°C" % (c, float(stop_c))
    if st is not None and st >= int(t["status_stop"]):
        return "stop", "Thermal Status %d 到硬上限 %d" % (st, int(t["status_stop"]))
    hot = []
    if ge(b, "battery_pause_c"):
        hot.append("电池 %.1f°C" % b)
    if ge(c, "cpu_pause_c"):
        hot.append("CPU %.1f°C" % c)
    if st is not None and st >= int(t["status_pause"]):
        hot.append("Thermal Status %d" % st)
    if hot:
        return "hot", "、".join(hot) + " 到过热档"
    warm = []
    if ge(b, "battery_reduce_c"):
        warm.append("电池 %.1f°C" % b)
    if ge(c, "cpu_reduce_c"):
        warm.append("CPU %.1f°C" % c)
    if st is not None and st >= int(t["status_reduce"]):
        warm.append("Thermal Status %d" % st)
    if warm:
        return "reduced", "、".join(warm) + " 到降速档"
    cool = (b is None or b <= float(t["battery_resume_c"])) and (c is None or c <= float(t["cpu_resume_c"])) \
        and (st is None or st < int(t["status_reduce"]))
    if prev in ("reduced", "hot") and not cool:
        return "reduced", "降温中（滞回）"
    return "none", ""


def is_plugged(plugged):
    """插电 = ac 或 usb 供电。不看电流方向：acc 在 75–80% 主动停充时电流不在充电方向，仍算插电。"""
    return bool(plugged) and any(p in ("ac", "usb") for p in plugged)


def power_rules_on(dcfg):
    return dcfg.get("min_level_start") is not None or dcfg.get("min_level_stop") is not None


def iso_epoch(s):
    """"2026-12-10T08:00:00Z" / "2026-12-10T08:00:00.123Z" -> UTC 秒（float）。格式不对抛 ValueError。"""
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d{1,9})?Z$", s or "")
    if not m:
        raise ValueError("时间格式不对：%r" % (s,))
    return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) + float(m.group(2) or 0)


def sample_missing(readings, dcfg, battery_required):
    """这份读数缺了判断要用的项就返回缺的项名；缺项的读数不算新读数（读不到不能当成「不热」「电量够」）。"""
    missing = []
    if battery_required and readings.get("battery_temp_c") is None:
        missing.append("battery_temp_c")
    if power_rules_on(dcfg) and readings.get("battery_level") is None:
        missing.append("battery_level")
    if dcfg.get("require_plugged") and readings.get("plugged") is None:
        missing.append("plugged")
    return missing


def sample_deadline(received, age_s, stale_s):
    """唯一截止点：本机收到的时刻 + (stale_s − 源端读数的年龄)。只用本机时钟和读数年龄，不比较两边的时钟。"""
    return received + float(stale_s) - max(0.0, float(age_s or 0))


def device_gate(sample, now, dcfg):
    """读数和电量规则下不接任务的原因（空列表 = 可以接）。sample 为 None 表示还没有读数（冷启动）。"""
    if sample is None:
        return ["device_unknown"]
    if now >= sample["deadline"]:
        return ["device_stale"]
    r = sample["readings"]
    out = []
    start = dcfg.get("min_level_start")
    level = r.get("battery_level")
    if start is not None and (level is None or level < int(start)):
        out.append("battery_low:%s%%" % ("?" if level is None else level))
    if dcfg.get("require_plugged") and not is_plugged(r.get("plugged")):
        out.append("unplugged")
    return out


def device_abort(sample, now, dcfg):
    """跑的过程中要不要中止：返回 (错误码, 说明) 或 None。拔电不中止（继续跑到电量 ≤ min_level_stop）。"""
    if sample is None or now >= sample["deadline"]:
        return "device_stale", "设备读数过期（超过 %d 秒没有新读数），已停止并交回重新排队" % int(float(dcfg["stale_s"]))
    stop = dcfg.get("min_level_stop")
    level = sample["readings"].get("battery_level")
    if stop is not None and level is not None and level <= int(stop):
        return "battery_low", "电量 %d%% 到下限 %d%%，已停止并交回重新排队" % (level, int(stop))
    return None


def _empty_readings():
    return {"battery_temp_c": None, "battery_level": None, "charging": None, "plugged": None, "cpu_temp_c": None, "thermal_status": None}


def retry_threads(cpu_cfg, throttle_cfg, thermal_stops, cpu_count=None):
    """同一部片在这台手机上因过热被停过 thermal_stops 次：解码线程按次数减半（不低于 min_threads）。
    没被停过、或关掉了 retry_threads_halving：返回 None（用 cpu.threads 原样）。cpu.threads 是 0（ffmpeg 自动）时按 CPU 核数算。"""
    if thermal_stops <= 0 or not throttle_cfg.get("retry_threads_halving", True):
        return None
    base = int((cpu_cfg or {}).get("threads") or 0) or int(cpu_count or os.cpu_count() or 8)
    return max(int(throttle_cfg.get("min_threads", 1)), base >> int(thermal_stops))


def source_key(request):
    """认「同一部片」用：原片（路径 / 名字 / URI）+ 成品名。调度服务每次派发的 worker 任务 id 都不一样，不能用 id。"""
    src = request.get("source") or {}
    return (src.get("path") or src.get("name") or src.get("uri"), (request.get("output") or {}).get("basename"))


def launch_prefix(cpu, which=shutil.which):
    """nice / taskset 包装（命令找不到就跳过并在第二个返回值里说明）。"""
    prefix, missing = [], []
    if cpu.get("nice"):
        cmd = list(cpu.get("nice_cmd") or [])
        if cmd and which(cmd[0]):
            prefix += cmd + [str(int(cpu["nice"]))]
        else:
            missing.append("nice")
    if cpu.get("affinity"):
        cmd = list(cpu.get("taskset_cmd") or [])
        if cmd and which(cmd[0]):
            prefix += cmd + [str(cpu["affinity"])]
        else:
            missing.append("taskset")
    return prefix, missing


def parse_ffmpeg_version(text):
    m = re.search(r"ffmpeg version (\S+)", text or "")
    return m.group(1) if m else None


def resolve_source(src):
    """JobRequest.source -> ("path", 本地路径) 或 ("http", URL)。"""
    if src.get("path"):
        return "path", src["path"]
    uri = src["uri"]
    if uri.startswith("file://"):
        return "path", unquote(urlsplit(uri).path)
    return "http", uri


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


# 成品 mp4 里 0 号流是视频（-map 先映射视频）。这些写法只命中视频流，拿出来由 worker 合成一条；
# 不带流说明的 -bsf 同时命中音频，留在原处（视频这边被后面的 -bsf:v 盖掉，音频照旧）。
VIDEO_ONLY_BSF_FLAGS = ("-bsf:v", "-bsf:V", "-bsf:v:0", "-bsf:V:0", "-bsf:0")
VIDEO_BSF_FLAGS = VIDEO_ONLY_BSF_FLAGS + ("-bsf",)


def split_video_bsf(extra_args):
    """从 extra_args 里找原命令对视频流生效的码流过滤器，返回（剩下的参数，过滤器链或 None）。
    ffmpeg 同一条流命中多个 -bsf 选项时只用最后一个（fftools/ffmpeg_opt.c opt_match_per_stream：
    "only the last option ... will be used"），所以取最后一个命中视频流的值、整条原样保留；
    前面被它盖掉的不会被重新启用（审查 R2）。只命中视频的写法从参数里拿掉，-bsf 留着给音频。"""
    rest, chain = [], None
    i = 0
    while i < len(extra_args):
        a = extra_args[i]
        if a in VIDEO_BSF_FLAGS and i + 1 < len(extra_args):
            value = str(extra_args[i + 1]).strip()
            chain = value or None
            if a in VIDEO_ONLY_BSF_FLAGS:
                i += 2
                continue
        rest.append(a)
        i += 1
    return rest, chain


def build_ffmpeg_args(cfg, source_path, probe, target, part_path, embedded_subs, input_args=()):
    streams = probe.get("streams") or []
    v = main_video(streams)
    a = select_audio(streams, target["audio"].get("languages"))
    vt, at = target["video"], target["audio"]
    enc = cfg["encoders"][vt["codec"]]
    args = list(cfg["ffmpeg"]) + ["-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                                   "-progress", "pipe:1", "-nostats"]
    threads = int((cfg.get("cpu") or {}).get("threads") or 0)
    if threads > 0:
        args += ["-threads", str(threads), "-filter_threads", str(threads)]
    args += list(input_args) + ["-i", source_path, "-map", "0:%d" % v["index"]]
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
    extra = list(enc.get("extra_args") or [])
    bsf_chain = None
    if vt["codec"] == "hevc":
        extra, bsf_chain = split_video_bsf(extra)
    args += extra
    # 色彩标记显式写死（M-775）：不写的话 c2.qti.hevc.encoder 自己定，平常是 smpte170m / 原色 unknown / 矩阵 GBR，
    # 偶尔会写成 smpte2084（E08、E09 因此被判成 HDR10）。放在 extra_args 后面，同名参数以这里为准。
    args += list(COLOR_ARGS[vt["dynamic_range"]])
    # 编码器写进 VUI 的色彩字段不可信（M-777）：HEVC 成品再用 hevc_metadata 改写一遍，verify_output 仍兜底。
    # ffmpeg 同一输出流的 -bsf 只认最后一个，所以 extra_args 里原本对视频生效的那条过滤器链（比如 hevc_metadata=level=153）
    # 不能另写一个 -bsf:v 盖掉，而是在它后面接上色彩改写，合成一条：原链原样在前，色彩字段以链尾为准。
    if vt["codec"] == "hevc":
        color_bsf = HEVC_METADATA_BSF[vt["dynamic_range"]]
        args += ["-bsf:v", bsf_chain + "," + color_bsf if bsf_chain else color_bsf]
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
    return tow_api.estimate_output_bytes(target, duration_s)


def color_of(probe):
    """ffprobe JSON -> 主视频流的色彩标记（原色 / 传递特性 / 矩阵），给 verify_output 用。
    不放进 ProbeSummary：接口 v1 的 video 不允许多余字段，旧调度服务会拒。"""
    v = main_video(probe.get("streams") or []) or {}
    return {"primaries": v.get("color_primaries"), "transfer": v.get("color_transfer"),
            "matrix": v.get("color_space")}


def _color_problems(color, dynamic_range):
    """色彩标记不对的问题，按 (错误码, 说明) 给出。矩阵 GBR、原色 unknown 不管目标是什么都不合格。"""
    want = COLOR_WANT[dynamic_range]
    got = {k: (color or {}).get(k) or None for k in ("primaries", "transfer", "matrix")}
    gbr = (got["matrix"] or "").lower() == "gbr"
    unknown = (got["primaries"] or "unknown").lower() in ("unknown", "unspecified")
    problems = []
    if gbr:
        problems.append(("verify_color_gbr", "矩阵是 GBR（编码器没按参数写色彩标记），要 %s" % want["matrix"]))
    if unknown:
        problems.append(("verify_color_unknown", "原色是 %s（没有色彩标记），要 %s" % (got["primaries"] or "缺失", want["primaries"])))
    for key, label in (("primaries", "原色"), ("transfer", "传递特性"), ("matrix", "矩阵")):
        if (key == "matrix" and gbr) or (key == "primaries" and unknown) or got[key] == want[key]:
            continue
        what = "%s %s，要 %s" % (label, got[key] or "缺失", want[key])
        if key == "transfer" and dynamic_range == "sdr" and got[key] == "smpte2084":
            what += "（成品被标成了 HDR10）"
        elif key == "transfer" and dynamic_range == "hdr10":
            what += "（不是 HDR10）"
        problems.append(("verify_color_mismatch", what))
    return problems


def verify_output(summary, target, source_duration, vcfg, color):
    """成品是否符合目标规格；返回 [(错误码, 说明)]（空 = 通过）。
    color 是 color_of(成品的 ffprobe)。色彩问题的错误码是 verify_color_*，其他问题是 verify_failed；
    任务失败时用 failure_code() 挑一个。"""
    problems = []
    vt, at = target["video"], target["audio"]
    v = summary["video"]

    def bad(msg):
        problems.append((VERIFY_FAILED, msg))

    if v["codec"] != vt["codec"]:
        bad("视频编码 %s，要 %s" % (v["codec"], vt["codec"]))
    want_profile = {"main10": "main 10", "main": "main", "high": "high"}[vt["profile"]]
    if (v["profile"] or "").lower() != want_profile:
        bad("profile %s，要 %s" % (v["profile"], vt["profile"]))
    if v["level"] is None or float(v["level"]) > float(vt["level"]) + 1e-9:
        bad("level %s，上限 %s" % (v["level"], vt["level"]))
    if v["width"] <= 0 or v["width"] > vt["max_width"] or v["height"] <= 0 or v["height"] > vt["max_height"]:
        bad("分辨率 %dx%d，上限 %dx%d" % (v["width"], v["height"], vt["max_width"], vt["max_height"]))
    problems += _color_problems(color, vt["dynamic_range"])
    auds = summary["audio"]
    if not auds:
        bad("没有音轨")
    else:
        if auds[0]["codec"] != at["codec"]:
            bad("音频编码 %s，要 %s" % (auds[0]["codec"], at["codec"]))
        if (auds[0]["channels"] or 0) > at["channels"]:
            bad("声道 %s，上限 %s" % (auds[0]["channels"], at["channels"]))
    tol = max(float(vcfg["duration_tolerance_s"]), float(vcfg["duration_tolerance_ratio"]) * source_duration)
    if abs(summary["duration_s"] - source_duration) > tol:
        bad("时长 %.1fs，原片 %.1fs（容差 %.1fs）" % (summary["duration_s"], source_duration, tol))
    return problems


def failure_code(problems):
    """校验不过时任务的错误码：有色彩问题就用第一条色彩问题的码（GBR > unknown > 不一致），否则 verify_failed。"""
    for code, _ in problems:
        if code != VERIFY_FAILED:
            return code
    return VERIFY_FAILED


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
        self.parts = {}            # job_id -> 本任务创建的 .part / staging 目录（重启后清理用）
        self.fenced = {}           # job_id -> 时间：DELETE 过但当时没有的 id，之后不许再提交（409），见 cancel_job
        self.cancel_flags = {}
        self.current = None
        self.stopping = False
        self.throttle = "none"
        self.clock = time.monotonic     # 读数截止点用本机单调时钟（测试里可以换掉）
        self.sample = None              # 最近一份完整的读数：{"readings", "collected_at", "collected_epoch", "received_at", "deadline"}
        self.device = {"battery_temp_c": None, "battery_level": None, "charging": None, "cpu_temp_c": None,
                       "thermal_status": None, "throttle": "none", "updated_at": None}
        self._tools = None
        self._health_cache = (0.0, None)
        self._guard_next = {}           # job_id -> 下次在编码之后的阶段看读数的时间（见 _guard）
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
        self.fenced = data.get("fenced", {})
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
        for jid in [j for j, t in self.fenced.items() if t < cutoff]:
            self.fenced.pop(jid, None)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"jobs": self.jobs, "parts": self.parts, "fenced": self.fenced}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)

    def _remove_parts(self, job_id):
        for p in self.parts.pop(job_id, []):
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
            except FileNotFoundError:
                pass
            except OSError as e:
                tow_api.log("删不掉 %s：%r" % (p, e))

    # ---------------------------------------------------------- 工具、存储、设备

    def tools(self):
        """(ffmpeg 版本, 缺的编码器列表, 问题)；启动后第一次用时探测，之后缓存。"""
        with self.lock:
            if self._tools is not None:
                return self._tools
        exe = self.cfg["ffmpeg"][0]
        if not (shutil.which(exe) or os.path.exists(exe)):
            info = (None, [], "ffmpeg_missing")
        else:
            rc, out = run_cmd(list(self.cfg["ffmpeg"]) + ["-hide_banner", "-version"], timeout=20)
            version = parse_ffmpeg_version(out) if rc == 0 else None
            missing, problem = [], None
            if self.cfg.get("encoder_check"):
                rc2, enc_out = run_cmd(list(self.cfg["ffmpeg"]) + ["-hide_banner", "-encoders"], timeout=20)
                if rc2 != 0:
                    problem = "ffmpeg_broken"
                else:
                    names = set(re.findall(r"^\s*[VAS][\w.]{5}\s+(\S+)", enc_out, re.M))
                    missing = sorted({e["encoder"] for e in self.cfg["encoders"].values()} - names)
            info = (version, missing, problem)
        with self.lock:
            self._tools = info
        return info

    def storage_support(self):
        st = self.cfg["storage"]
        src, out = [], []
        if self.cfg["allowed_roots"]:
            src.append("path")
            out.append("path")
        if st.get("http"):
            src.append("http")
            out.append("upload")
        return {"source": src, "output": out}

    def _push_mode(self):
        return self.cfg["device"].get("source") == "push"

    def read_device(self):
        """拿一次温控和电量规则用的读数（battery_temp_c / cpu_temp_c / thermal_status / battery_level / plugged / charging）。
        local：读本机，读全了就记成一份新读数（年龄 0）；push：不读本机，返回最近一次推来的读数（没有就全是 None）。"""
        if self._push_mode():
            with self.lock:
                return dict(self.sample["readings"]) if self.sample else _empty_readings()
        bat = read_battery(self.cfg["battery"])
        cpu = read_max_temp_c(self.cfg["thermal"])
        readings = {
            "battery_temp_c": bat["temp_c"],
            "battery_level": bat["level"],
            "charging": bat["charging"],
            "plugged": bat.get("plugged"),
            "cpu_temp_c": None if cpu is None else round(cpu, 1),
            "thermal_status": read_thermal_status(self.cfg["thermal"]),
        }
        now = self.clock()
        with self.lock:
            if not sample_missing(readings, self.cfg["device"], self.cfg["battery"].get("required")):
                self.sample = {"readings": readings, "collected_at": tow_api.utc_now(), "collected_epoch": None,
                               "received_at": tow_api.utc_now(), "deadline": sample_deadline(now, 0, self.cfg["device"]["stale_s"])}
            self._set_device(readings, tow_api.utc_now())
        return readings

    def _set_device(self, readings, updated_at):
        self.device = {
            "battery_temp_c": readings.get("battery_temp_c"),
            "battery_level": readings.get("battery_level"),
            "charging": readings.get("charging"),
            "cpu_temp_c": readings.get("cpu_temp_c"),
            "thermal_status": readings.get("thermal_status"),
            "throttle": self.throttle,
            "updated_at": updated_at,
            "plugged": readings.get("plugged"),
        }

    def device_status(self):
        """capabilities.device：最近的读数，加上来源、源端采集时间、是否过期。"""
        now = self.clock()
        with self.lock:
            dev = dict(self.device, throttle=self.throttle, source=self.cfg["device"].get("source") or "local")
            dev["collected_at"] = self.sample["collected_at"] if self.sample else None
            dev["stale"] = None if self.sample is None else now >= self.sample["deadline"]
        return dev

    def push_device(self, report):
        """POST /v1/device：调度服务推来的读数（只在 device.source=push 时接收）。
        只有比上一份新（collected_at 更晚）、而且判断要用的项都在的读数才算新读数，才更新截止点；
        同一份采样被重复推送不续期。返回 (200, 结果)。"""
        dcfg = self.cfg["device"]
        if not self._push_mode():
            raise tow_api.ApiError(404, "not_found", "这台 worker 不收推送的读数（device.source 不是 push）")
        try:
            epoch = iso_epoch(report["collected_at"])
        except ValueError as e:
            raise tow_api.ApiError(400, "bad_request", str(e))
        readings = {k: report.get(k) for k in ("battery_temp_c", "battery_level", "charging", "plugged", "cpu_temp_c", "thermal_status")}
        missing = sample_missing(readings, dcfg, self.cfg["battery"].get("required"))
        now = self.clock()
        with self.lock:
            prev = self.sample
            if missing:
                accepted, reason = False, "incomplete:" + ",".join(missing)
            elif prev is not None and prev["collected_epoch"] is not None and epoch <= prev["collected_epoch"]:
                accepted, reason = False, "not_newer"
            else:
                accepted, reason = True, None
                self.sample = {"readings": readings, "collected_at": report["collected_at"], "collected_epoch": epoch,
                               "received_at": tow_api.utc_now(),
                               "deadline": sample_deadline(now, report.get("age_s"), dcfg["stale_s"])}
                self._set_device(readings, tow_api.utc_now())
                self._health_cache = (0.0, None)
            stale_in = None if self.sample is None else round(self.sample["deadline"] - now, 1)
        return 200, {"accepted": accepted, "reason": reason, "stale_in_s": stale_in, "device": self.device_status()}

    # ---------------------------------------------------------- 健康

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
            _version, missing, problem = self.tools()
            if problem:
                healthy = False
                reasons.append(problem)
            for e in missing:
                healthy = False
                reasons.append("encoder_missing:%s" % e)
            for root in self.cfg["allowed_roots"]:
                try:
                    os.listdir(root)
                except OSError:
                    healthy = False
                    reasons.append("root_unavailable:%s" % root)
            st = self.cfg["storage"]
            if st.get("http"):
                try:
                    os.makedirs(st["staging_dir"], exist_ok=True)
                    if not os.access(st["staging_dir"], os.W_OK):
                        raise OSError("not writable")
                except OSError:
                    healthy = False
                    reasons.append("staging_unavailable")
            if not self.cfg["allowed_roots"] and not st.get("http"):
                healthy = False
                reasons.append("no_storage")
            readings = self.read_device()
            if not self._push_mode() and readings["battery_temp_c"] is None and self.cfg["battery"].get("required"):
                healthy = False
                reasons.append("battery_unreadable")
            accepting = healthy
            with self.lock:
                gate = device_gate(self.sample, self.clock(), self.cfg["device"])
            if gate:
                accepting = False
                reasons.extend(gate)
            if os.path.exists(os.path.join(self.cfg["state_dir"], "paused")):
                accepting = False
                reasons.append("paused")
            th = self.cfg["throttle"]
            b = readings["battery_temp_c"]
            if b is not None and b >= float(th["battery_reduce_c"]):
                accepting = False
                reasons.append("battery:%.0fC" % b)
            temp = readings["cpu_temp_c"]
            if temp is not None and temp >= float(self.cfg["thermal"]["start_max_c"]):
                accepting = False
                reasons.append("thermal:%.0fC" % temp)
            status = readings["thermal_status"]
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
        device = self.device_status()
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
            "storage": self.storage_support(),
            "ffmpeg_version": self.tools()[0],
            "device": device,
        })
        return caps

    def _check_storage(self, request):
        """按存储方式检查请求；不合规抛 ApiError。"""
        support = self.storage_support()
        kind, src = resolve_source(request["source"])
        out = request["output"]
        if kind == "path":
            if "path" not in support["source"]:
                raise tow_api.ApiError(422, "unsupported_target", "这台 worker 不能读本地路径（没有 allowed_roots），要用 HTTP 源")
            if not within_roots(src, self.cfg["allowed_roots"]):
                raise tow_api.ApiError(400, "path_not_allowed", "路径不在允许的目录内：%s" % src)
        elif "http" not in support["source"]:
            raise tow_api.ApiError(422, "unsupported_target", "这台 worker 没开 HTTP 源（storage.http）")
        if out.get("upload"):
            if "upload" not in support["output"]:
                raise tow_api.ApiError(422, "unsupported_target", "这台 worker 没开上传（storage.http）")
            return
        if "path" not in support["output"]:
            raise tow_api.ApiError(422, "unsupported_target", "这台 worker 不能直接写目录，要给 output.upload")
        out_dir = out.get("directory") or (posixpath.dirname(src) if kind == "path" else None)
        if out_dir is None:
            raise tow_api.ApiError(400, "bad_request", "HTTP 源要配 output.upload 或 output.directory")
        if not within_roots(out_dir, self.cfg["allowed_roots"]):
            raise tow_api.ApiError(400, "path_not_allowed", "路径不在允许的目录内：%s" % out_dir)

    def submit(self, request):
        with self.lock:
            existing = self.jobs.get(request["id"])
            if existing is not None:
                if tow_api.same_request(existing["request"], request):
                    return 200, copy.deepcopy(existing)
                raise tow_api.ApiError(409, "id_conflict", "id 已被另一份请求占用")
            if request["id"] in self.fenced:
                raise tow_api.ApiError(409, "id_conflict", "这个 id 已经被取消过，不能再提交")
        reason = tow_api.target_unsupported_reason(request["target"], self.cfg["capabilities"])
        if reason:
            raise tow_api.ApiError(422, "unsupported_target", reason)
        if request["target"]["video"]["codec"] not in self.cfg["encoders"]:
            raise tow_api.ApiError(422, "unsupported_target", "没有配置 %s 编码器" % request["target"]["video"]["codec"])
        self._check_storage(request)
        healthy, accepting, reasons = self.health()
        if not accepting:
            raise tow_api.ApiError(503, "busy" if healthy else "unhealthy", "现在不接任务：%s" % ", ".join(reasons), True)
        with self.lock:
            if request["id"] in self.jobs:  # 并发提交同一个 id
                return self.submit(request)
            if request["id"] in self.fenced:   # 校验期间被取消了（DELETE 先到）：不入队
                raise tow_api.ApiError(409, "id_conflict", "这个 id 已经被取消过，不能再提交")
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
                # 没有这个任务：封住这个 id（持久化），之后同 id 的提交一律 409。
                # 调度服务据此确认「还在路上的旧提交」不会在它放行（drain 判空闲）之后再入队
                self.fenced[job_id] = time.time()
                self._save()
                raise tow_api.fenced_error()      # 封住、落盘之后才回 404 fenced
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
                    self.throttle = "none"
                    self.cancel_flags.pop(job["id"], None)
                    self._guard_next.pop(job["id"], None)
                    self._health_cache = (0.0, None)

    def _check_cancel(self, job_id):
        with self.lock:
            if self.cancel_flags.get(job_id):
                raise Cancelled()

    def _guard(self, job_id, force=False):
        """编码结束之后（校验、算哈希、上传）的检查：人工取消，以及读数过期 / 电量到下限（和编码时同样的规则，C2 / C3）。
        读数每 thermal.poll_s 看一次（local 模式要读本机）；force 时马上看。中止抛 JobFailure（可重试），上传中途中止时存储端丢掉没传完的临时文件。"""
        self._check_cancel(job_id)
        now = time.time()
        if not force and now < self._guard_next.get(job_id, 0.0):
            return
        self._guard_next[job_id] = now + float(self.cfg["thermal"]["poll_s"])
        self.read_device()
        with self.lock:
            abort = device_abort(self.sample, self.clock(), self.cfg["device"])
        if abort:
            tow_api.log("任务 %s（编码之后）：%s" % (job_id, abort[1]))
            raise JobFailure(abort[0], abort[1], True)

    def _track_part(self, job_id, path):
        with self.lock:
            self.parts.setdefault(job_id, [])
            if path not in self.parts[job_id]:
                self.parts[job_id].append(path)
            self._save()

    def _probe(self, path, guard=None, timeout=600.0):
        """跑 ffprobe。guard：等结果期间每 thermal.poll_s 调一次（校验成品时传 _guard：读数过期、电量到下限、人工取消
        都能在 ffprobe 还没返回时就中止），它抛异常就杀掉 ffprobe 再往外抛。"""
        argv = list(self.cfg["ffprobe"]) + ["-v", "error", "-show_format", "-show_streams", "-of", "json", path]
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            raise JobFailure("ffmpeg_failed", "ffprobe 跑不起来：%r" % e, True)
        deadline = time.time() + timeout
        step = float(self.cfg["thermal"]["poll_s"]) if guard else timeout
        try:
            while True:
                try:
                    out, _ = proc.communicate(timeout=max(0.01, min(step, deadline - time.time())))
                    break
                except subprocess.TimeoutExpired:
                    if guard:
                        guard()
                    if time.time() >= deadline:
                        raise JobFailure("ffmpeg_failed", "ffprobe %d 秒没有返回" % int(timeout), True)
        except BaseException:
            proc.kill()
            proc.communicate()
            raise
        if proc.returncode != 0:
            return None
        try:
            return json.loads(out.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            return None

    def _set_phase(self, job, state, phase, **extra):
        with self.lock:
            job["state"] = state
            job["progress"]["phase"] = phase
            job["progress"].update(extra)
            job["updated_at"] = tow_api.utc_now()
            self._save()

    def _run(self, job):
        req = job["request"]
        target = req["target"]
        basename = req["output"]["basename"]
        kind, src = resolve_source(req["source"])
        upload = (req["output"].get("upload") or {}).get("url")

        # ---- 原片
        if kind == "path":
            if not os.path.isfile(src):
                raise JobFailure("source_missing", "原片不存在：%s" % src)
            size = os.path.getsize(src)
            listing_path, listdir, fetch = src, os.listdir, None
        else:
            try:
                size = tow_files.head_size(src)
            except tow_files.TransferError as e:
                raise JobFailure(e.code, e.message, e.retryable)
            subs = {s["name"]: s["uri"] for s in req["source"].get("external_subtitles") or []}
            listing_path = posixpath.join("/source", req["source"].get("name") or "source")
            listdir = lambda _d: sorted(subs)  # noqa: E731 —— HTTP 源列不了目录，用调用方给的外挂字幕清单
            fetch = subs
        if req["source"].get("size_bytes") is not None and int(req["source"]["size_bytes"]) != size:
            raise JobFailure("source_changed", "原片大小 %d，提交时是 %d" % (size, req["source"]["size_bytes"]))

        # ---- 成品位置
        if upload:
            work_dir = os.path.join(self.cfg["storage"]["staging_dir"], job["id"])
            if os.path.exists(work_dir):
                shutil.rmtree(work_dir)
            os.makedirs(work_dir)
            self._track_part(job["id"], work_dir)
            st = self._probe_upload(upload, basename + ".mp4")
            if st == "exists":
                raise JobFailure("output_exists", "成品已存在（存储端）：%s.mp4" % basename)
        else:
            work_dir = req["output"].get("directory") or posixpath.dirname(src)
            if not os.path.isdir(work_dir):
                raise JobFailure("path_not_allowed", "输出目录不存在：%s" % work_dir)
        final = posixpath.join(work_dir, basename + ".mp4")
        part = final + ".part"
        if not upload and os.path.exists(final):
            raise JobFailure("output_exists", "成品已存在：%s" % final)
        self._claim_part(job["id"], part)

        probe = self._probe(src, guard=lambda: self._guard(job["id"]))   # 经 HTTP 读原片可能卡住：等的时候也守住读数和电量
        if probe is None:
            raise JobFailure("unsupported_source" if kind == "path" else "source_unreachable",
                             "ffprobe 读不了原片", kind != "path")
        check_source(probe, target)
        duration = probe_duration(probe)
        need = estimate_bytes(target, duration) + int(self.cfg["space_margin_bytes"])
        free = shutil.disk_usage(work_dir).free
        if free < need:
            raise JobFailure("no_space", "%s 剩 %d 字节，估计要 %d" % ("本机暂存目录" if upload else "输出目录", free, need), True)

        embedded, external, skipped = plan_subtitles(probe, listing_path, basename, work_dir, target["subtitles"], listdir)
        for sub in embedded:
            self._track_part(job["id"], sub["path"] + ".part")
        input_args = self.cfg["storage"]["http_input_args"] if kind == "http" else ()
        args = build_ffmpeg_args(self._encode_cfg(job), src, probe, target, part, embedded, input_args)

        awake = KeepAwake(self.cfg["keep_awake"])
        awake.start()
        try:
            self._encode(job, args, duration, part)

            # ---- 本地校验（之后的阶段也要守住读数过期和电量下限，见 _guard）
            self._set_phase(job, "verifying", "verifying")
            self._guard(job["id"], force=True)
            out_probe = self._probe(part, guard=lambda: self._guard(job["id"]))
            if out_probe is None:
                raise JobFailure("verify_failed", "ffprobe 读不了成品", True)
            summary = summarize(out_probe, os.path.getsize(part))
            problems = verify_output(summary, target, duration, self.cfg["verify"], color_of(out_probe))
            if problems:
                raise JobFailure(failure_code(problems), "; ".join(m for _, m in problems), True)
            self._guard(job["id"], force=True)      # ffprobe 读大文件可能要一阵

            # ---- 外挂字幕（先放在成品旁边：path 方式就是最终位置，upload 方式是暂存目录）
            sidecars = []
            for sub in embedded:
                sp = sub["path"] + ".part"
                if not os.path.exists(sp) or os.path.getsize(sp) == 0:
                    skipped.append({"codec": "embedded", "language": sub["language"], "reason": "unsupported_codec"})
                    continue
                if self._place(sp, sub["path"], shared=not upload):
                    sidecars.append({"path": sub["path"], "language": sub["language"], "format": sub["format"], "origin": "embedded"})
            for ext in external:
                tmp = ext["path"] + ".part"
                self._track_part(job["id"], tmp)
                if fetch is None:
                    shutil.copyfile(ext["src"], tmp)
                else:
                    try:
                        tow_files.download(fetch[posixpath.basename(ext["src"])], tmp)
                    except tow_files.TransferError as e:
                        tow_api.log("外挂字幕下载失败，跳过：%s %s" % (posixpath.basename(ext["src"]), e.message))
                        continue
                if self._place(tmp, ext["path"], shared=not upload):
                    sidecars.append({"path": ext["path"], "language": ext["language"], "format": ext["format"], "origin": "external"})

            self._guard(job["id"], force=True)
            if upload:
                os.replace(part, final)
                result_path, sidecars = self._upload_outputs(job, upload, final, sidecars)
                with self.lock:
                    self.parts.pop(job["id"], None)
                shutil.rmtree(work_dir, ignore_errors=True)
            else:
                with self.lock:
                    # 片库目录是共享的：只用硬链接原子排他地放（目标已存在就失败，不覆盖），不用「先查再 rename」
                    if not self._place(part, final, shared=True):
                        raise JobFailure("output_exists", "成品在校验期间出现了：%s" % final)
                    self.parts.pop(job["id"], None)
                result_path = final
                summary["size_bytes"] = os.path.getsize(final)
        finally:
            awake.stop()

        with self.lock:
            self._finish(job, "succeeded", None, {
                "path": result_path, "size_bytes": summary["size_bytes"], "sidecars": sidecars,
                "skipped_subtitles": skipped, "probe": summary,
            })
        tow_api.log("任务 %s 完成：%s" % (job["id"], result_path))

    def _probe_upload(self, base, name):
        try:
            st = tow_files.probe_out(tow_files.join(base, name))
        except tow_files.TransferError as e:
            raise JobFailure(e.code, e.message, e.retryable)
        if st == "unknown_grant":
            raise JobFailure("upload_failed", "上传授权不存在或已收回", False)
        if st == "bad_name":
            raise JobFailure("upload_failed", "存储端不接受文件名：%s" % name, False)
        return st

    def _upload_outputs(self, job, base, final, sidecars):
        """先传外挂字幕再传成品（成品出现在存储端就表示齐了）。返回 (成品路径, 存储端的字幕列表)。"""
        files = [(s, s["path"]) for s in sidecars] + [(None, final)]
        total = sum(os.path.getsize(p) for _, p in files) or 1
        done_bytes = [0]
        self._set_phase(job, "verifying", "uploading", upload_percent=0.0)

        def check():
            self._guard(job["id"])

        def progress(sent, _size, offset):
            with self.lock:
                job["progress"]["upload_percent"] = round(min(100.0, 100.0 * (offset + sent) / total), 1)
                job["updated_at"] = tow_api.utc_now()

        uploaded = []
        result_path = None
        for meta, path in files:
            name = posixpath.basename(path)
            sha = tow_files.sha256_file(path, check)
            offset = done_bytes[0]
            res = None
            retries = int(self.cfg["storage"]["upload_retries"])
            for attempt in range(retries + 1):
                self._guard(job["id"], force=True)     # 每次（重）传之前都看一次，重试前的等待里读数可能过期
                try:
                    res = tow_files.upload(tow_files.join(base, name), path, sha256=sha,
                                           timeout=float(self.cfg["storage"]["upload_timeout_s"]), check=check,
                                           progress=lambda s, t, o=offset: progress(s, t, o))
                    break
                except tow_files.TransferError as e:
                    if e.code == "output_exists" and meta is not None:
                        tow_api.log("存储端已有 %s，不覆盖" % name)
                        break
                    if not e.retryable or attempt == retries:
                        raise JobFailure(e.code, "%s：%s" % (name, e.message), e.retryable)
                    tow_api.log("上传 %s 失败，第 %d 次重试：%s" % (name, attempt + 1, e.message))
                    time.sleep(min(30, 2 ** attempt))
            done_bytes[0] += os.path.getsize(path)
            if res is None:
                continue
            if meta is None:
                result_path = res["path"]
            else:
                uploaded.append(dict(meta, path=res["path"]))
        with self.lock:
            job["progress"]["upload_percent"] = 100.0
        return result_path, uploaded

    def _place(self, tmp, final, shared):
        """把临时文件放到最终名字；同名文件已存在（例如人工放的 .zh.srt）就不覆盖，返回 False。
        shared（片库目录）：只用硬链接，目标已存在时原子地失败；存储不支持硬链接就让任务失败，不退回 rename。
        不 shared（本机暂存目录，只有本任务写）：查一下再 rename 就够了（Android 应用目录未必允许硬链接）。"""
        if shared:
            try:
                return tow_files._place_no_overwrite(tmp, final)
            except tow_files.NoExclusivePublish as e:
                _remove_quiet(tmp)
                raise JobFailure("internal", "输出目录不支持硬链接，不能保证不覆盖，拒绝写入：%s" % e, False)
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

    def _encode_cfg(self, job):
        """这部片在这台手机上因过热被停过的，解码线程减半再跑（见 retry_threads）；否则用原配置。"""
        key = source_key(job["request"])
        with self.lock:
            stops = sum(1 for j in self.jobs.values()
                        if j is not job and j.get("state") == "failed" and (j.get("error") or {}).get("code") == "thermal"
                        and source_key(j.get("request") or {}) == key)
        threads = retry_threads(self.cfg["cpu"], self.cfg["throttle"], stops)
        if threads is None:
            return self.cfg
        tow_api.log("任务 %s：这部片在本机因过热停过 %d 次，解码线程降到 %d" % (job["id"], stops, threads))
        return dict(self.cfg, cpu=dict(self.cfg["cpu"], threads=threads))

    def _encode(self, job, args, duration, part=None):
        tcfg, mcfg, th = self.cfg["thermal"], self.cfg["mutex"], self.cfg["throttle"]
        prefix, missing = launch_prefix(self.cfg["cpu"])
        if missing:
            tow_api.log("CPU 限制命令找不到，跳过：%s" % ", ".join(missing))
        proc = subprocess.Popen(prefix + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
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
        level = "none"                 # 上报的档位：none / reduced（过热确认期间也报 reduced）
        hot_since = None
        hot_confirm = float(th.get("hot_confirm_s", 30.0))
        stall_s = float((self.cfg.get("watchdog") or {}).get("stall_s") or 0)
        last_sig, last_move = None, time.time()
        try:
            while proc.poll() is None:
                now = time.time()
                if now >= next_thermal:
                    next_thermal = now + float(tcfg["poll_s"])
                    readings = self.read_device()
                    # 先看读数和电量：读数过期（或者一直没读全）、电量到下限就中止。读不到的温度不能当成「不热」
                    with self.lock:
                        abort = device_abort(self.sample, self.clock(), self.cfg["device"])
                    if abort:
                        stop_reason = JobFailure(abort[0], abort[1], True)
                        tow_api.log("任务 %s：%s" % (job["id"], abort[1]))
                        break
                    new, why = decide_throttle(level, readings, th, tcfg["stop_c"])
                    if new == "stop":
                        stop_reason = JobFailure("thermal", why + "，已停止", True)
                        break
                    if new == "hot":
                        # 不暂停 ffmpeg（MediaCodec 被 SIGSTOP 会卡死）：过热持续 hot_confirm_s 就停止、交回重排
                        if hot_since is None:
                            hot_since = now
                            tow_api.log("任务 %s 过热（%s），持续 %d 秒就停止" % (job["id"], why, int(hot_confirm)))
                        if now - hot_since >= hot_confirm:
                            stop_reason = JobFailure("thermal", "%s，持续 %d 秒，已停止并交回重新排队" % (why, int(now - hot_since)), True)
                            break
                        new = "reduced"
                    else:
                        hot_since = None
                    if new != level:
                        tow_api.log("任务 %s 温控：%s -> %s（%s）" % (job["id"], level, new, why))
                        level = new
                        with self.lock:
                            self.throttle = level
                # 看门狗：进度（out_time）和成品文件（大小、修改时间）stall_s 秒都没变就判卡死。
                # 看文件是为了收尾阶段（例如 faststart 搬 moov）out_time 不再变、但文件还在写的情况
                out_now = progress["out_time_s"]
                sig = (out_now, _file_sig(part))
                if sig != last_sig:
                    last_sig, last_move = sig, now
                elif stall_s > 0 and now - last_move >= stall_s:
                    stop_reason = JobFailure("stalled", "ffmpeg 进度 %d 秒没动（停在 %.1f 秒），判定卡死，已停止" % (int(now - last_move), out_now), True)
                    tow_api.log("任务 %s：%s" % (job["id"], stop_reason.message))
                    break
                with self.lock:
                    cancelled = bool(self.cancel_flags.get(job["id"]))
                    out_t = progress["out_time_s"]
                    job["progress"] = {
                        "percent": round(min(100.0, 100.0 * out_t / duration), 1) if duration else None,
                        "speed": progress["speed"],
                        "out_time_s": round(out_t, 1),
                        "eta_s": round((duration - out_t) / progress["speed"], 0)
                        if progress["speed"] and duration and duration > out_t else None,
                        "phase": "encoding",
                        "throttle": level,
                    }
                    job["updated_at"] = tow_api.utc_now()
                if cancelled:
                    stop_reason = "cancel"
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
            with self.lock:
                self.throttle = "none"
        if stop_reason == "cancel":
            raise Cancelled()
        if isinstance(stop_reason, JobFailure):
            raise stop_reason
        if proc.returncode != 0:
            raise JobFailure("ffmpeg_failed", "ffmpeg 退出码 %s：%s" % (proc.returncode, " | ".join(stderr_tail[-5:])[:800]), True)
        self._check_cancel(job["id"])


def _file_sig(path):
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass


def _terminate(proc):
    _signal_group(proc, signal.SIGTERM)
    _signal_group(proc, signal.SIGCONT)   # 万一进程被别人（例如人工 kill -STOP）停住，要继续才能处理 SIGTERM
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGKILL)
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
    version, missing, problem = worker.tools()
    tow_api.log("tow-worker %s 监听 %s:%d，存储 %s，ffmpeg %s%s" % (
        cfg["instance"], cfg["listen"], srv.server_address[1], worker.storage_support(), version,
        "，缺编码器 %s" % missing if missing else (("，" + problem) if problem else "")))
    # 不用 threading.Event 等退出：原因见 tow_api.wait_for_exit_signal（M-770）
    tow_api.wait_for_exit_signal()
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
