"""worker 测试用的临时环境：假片库目录、假 ffmpeg/ffprobe/系统命令、配置。"""

import copy
import json
import os
import shutil
import sys
import tempfile

import tow_worker

FAKES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes")
PY = sys.executable


def source_probe(width=3840, height=1608, transfer="smpte2084", duration=120.0, subs=(), audio=(("truehd", 8, "chi"),), dovi=None):
    streams = [{"index": 0, "codec_type": "video", "codec_name": "hevc", "profile": "Main 10", "level": 183,
                "width": width, "height": height, "pix_fmt": "yuv420p10le", "color_transfer": transfer,
                "disposition": {}}]
    if dovi:
        streams[0]["side_data_list"] = [dovi]
    for codec, ch, lang in audio:
        streams.append({"index": len(streams), "codec_type": "audio", "codec_name": codec, "channels": ch,
                        "tags": {"language": lang}, "disposition": {"default": 1 if len(streams) == 1 else 0}})
    for codec, lang, forced in subs:
        streams.append({"index": len(streams), "codec_type": "subtitle", "codec_name": codec,
                        "tags": {"language": lang}, "disposition": {"forced": 1 if forced else 0}})
    return {"format": {"format_name": "matroska,webm", "duration": str(duration)}, "streams": streams}


class Env:
    def __init__(self, **cfg_over):
        self.tmp = tempfile.mkdtemp(prefix="tow-worker-")
        self.media = os.path.join(self.tmp, "media")
        os.makedirs(self.media)
        self.ctl = os.path.join(self.tmp, "ctl.json")
        self.set_ctl()
        sysargv = [PY, os.path.join(FAKES, "fake_sys.py"), self.ctl]
        cfg = {
            "instance": "test-phone",
            "listen": "127.0.0.1",
            "port": 0,
            "state_dir": os.path.join(self.tmp, "state"),
            "allowed_roots": [self.media],
            "ffmpeg": [PY, os.path.join(FAKES, "fake_ffmpeg.py"), self.ctl],
            "ffprobe": [PY, os.path.join(FAKES, "fake_ffprobe.py")],
            "thermal": {"read_cmd": sysargv + ["temp"], "status_cmd": sysargv + ["status"], "poll_s": 0.1},
            "battery": {"read_cmd": sysargv + ["battery"]},
            "cpu": {"nice": 0},
            "storage": {"staging_dir": os.path.join(self.tmp, "staging")},
            "mutex": {"check_cmd": sysargv + ["mutex"], "poll_s": 0.1},
            "keep_awake": {"start_cmds": [sysargv + ["awake", "start"]], "loop_cmds": [sysargv + ["awake", "loop"]],
                           "loop_s": 0.1, "stop_cmds": [sysargv + ["awake", "stop"]]},
            "space_margin_bytes": 0,
            "health_cache_s": 0,
        }
        self.cfg = tow_worker.merge(tow_worker.DEFAULT_CONFIG, tow_worker.merge(cfg, cfg_over))

    def set_ctl(self, **values):
        with open(self.ctl, "w", encoding="utf-8") as f:
            json.dump(values, f)

    def add_source(self, rel, probe=None, extra_files=()):
        path = os.path.join(self.media, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"FAKEPROBE:" + json.dumps(probe or source_probe()).encode("utf-8"))
        for name, content in extra_files:
            with open(os.path.join(os.path.dirname(path), name), "w", encoding="utf-8") as f:
                f.write(content)
        return path

    def ffmpeg_calls(self):
        p = os.path.join(self.tmp, "ffmpeg_calls.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def awake_log(self):
        p = os.path.join(self.tmp, "awake.log")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return f.read().split()

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def hdr_request(job_id, source, basename, **over):
    req = {
        "id": job_id,
        "source": {"path": source},
        "output": {"basename": basename},
        "target": {
            "container": "mp4",
            "video": {"codec": "hevc", "profile": "main10", "level": "5.1", "max_width": 3840, "max_height": 2160,
                      "dynamic_range": "hdr10", "rate_control": "cbr", "bitrate_kbps": 35000},
            "audio": {"codec": "aac", "channels": 6, "bitrate_kbps": 384},
            "subtitles": {"mode": "sidecar_text"},
        },
    }
    for k, v in over.items():
        req[k] = v
    return copy.deepcopy(req)
