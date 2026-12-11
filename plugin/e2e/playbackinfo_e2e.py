#!/usr/bin/env python3
"""M-776 端到端验证（只在 GitHub Actions 里跑）：真 Jellyfin 12.4 容器 + 本插件，证明

1. 插件能把全局动作过滤器加进 Jellyfin 的 MVC 管线（PlaybackInfo 的返回顺序真的变了）；
2. 前提成立：开关关着时，被点的原片这台设备放不了，Jellyfin 仍把它钉在第一位；
3. 开关开着时：只有成品能直放 → 成品第一；都能直放 → 原片第一；都不能 → 顺序不变；带 MediaSourceId → 只回这一个；
4. 开关关回去立即恢复 Jellyfin 原行为；
5. （--file-transformation）装了 File Transformation 12.4 时：插件检测到并注册成功；只有总开关 + 网页子开关都开时
   /web/index.html 才注入一次脚本，关掉立即不注入；没装时报告未检测到；脚本匿名可取。
6. （M-815）默认 PGS 渲染脚本：开关 DefaultRenderPgsWebScript 默认开；装了 File Transformation 时 index.html 在 <head>
   最前面（jellyfin-web 自己的脚本之前）注入一次，和选版本脚本互不影响，关掉立即不注入；脚本接口匿名可取，
   开关关着时只回空注释。

片库由 workflow 事先用容器里的 jellyfin-ffmpeg 生成：
  /media/Movies/E2E Movie (2020)/E2E Movie (2020).mkv                  原片，mpeg4（测试设备放不了）
  /media/Movies/E2E Movie (2020)/E2E Movie (2020) - 1080p HEVC SDR.mp4  成品命名（内容是 h264，测试设备能放）
只用标准库。
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

PLUGIN_ID = "e8ecaa6d-c322-471d-a34b-49e9b8092548"
MARKER = 'data-transcode-offload="directplay"'
PGS_MARKER = 'data-transcode-offload="pgsdefault"'
PGS_TAG_START = '<script defer src="../TranscodeOffload/web/pgsdefault.js"'
CLIENT = 'MediaBrowser Client="m776-e2e", Device="ci", DeviceId="m776-e2e-1", Version="1.0"'

TRANSCODE = [{"Container": "ts", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac",
              "Protocol": "hls", "Context": "Streaming"}]
MP4_H264 = {"Container": "mp4,m4v,mov", "Type": "Video", "VideoCodec": "h264"}
MKV_MPEG4 = {"Container": "mkv,webm,matroska", "Type": "Video", "VideoCodec": "mpeg4"}


def profile(direct):
    return {"Name": "m776-e2e", "MaxStreamingBitrate": 120000000, "MaxStaticBitrate": 120000000,
            "DirectPlayProfiles": direct, "TranscodingProfiles": TRANSCODE,
            "CodecProfiles": [], "ContainerProfiles": [], "SubtitleProfiles": []}


class Api:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.token = None

    def call(self, method, path, body=None, ok=(200, 204)):
        data = None if body is None else json.dumps(body).encode()
        auth = CLIENT + (f', Token="{self.token}"' if self.token else "")
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": auth, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                status = r.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            status = e.code
        if status not in ok:
            raise RuntimeError(f"{method} {path} -> {status}: {raw[:500]!r}")
        return json.loads(raw) if raw else None


def wait(desc, fn, timeout=240, every=2):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001 - 等待期间的错误只记最后一个
            last = e
        time.sleep(every)
    raise RuntimeError(f"等待超时：{desc}（最后的错误：{last}）")


def check(cond, msg, dump=None):
    if not cond:
        if dump is not None:
            print(json.dumps(dump, ensure_ascii=False, indent=2)[:6000])
        raise AssertionError(msg)
    print("OK  " + msg)


def summary(sources):
    return [{"Id": s["Id"], "Path": s.get("Path"), "SupportsDirectPlay": s.get("SupportsDirectPlay"),
             "TranscodingSubProtocol": s.get("TranscodingSubProtocol"),
             "TranscodeReasons": s.get("TranscodeReasons")} for s in sources]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8096")
    ap.add_argument("--container", default="", help="docker 容器名：给了就检查日志里有过滤器的记录")
    ap.add_argument("--file-transformation", action="store_true", help="容器里装了 File Transformation：验证网页脚本注入")
    a = ap.parse_args()
    api = Api(a.url)

    # 12.4 启动期间先由 SetupServer 占着端口（回的不是 PublicSystemInfo），等到真正的服务器回出版本号
    def public_info():
        r = api.call("GET", "/System/Info/Public")
        return r if isinstance(r, dict) and r.get("Version") else None

    info = wait("Jellyfin 启动", public_info)
    print("Jellyfin", info.get("Version"), "StartupWizardCompleted", info.get("StartupWizardCompleted"))
    check(str(info.get("Version", "")).startswith("12.4"), f"Jellyfin 版本是 12.4（实际 {info.get('Version')}）")

    # 启动向导：建管理员
    api.call("POST", "/Startup/Configuration",
             {"UICulture": "en-US", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"})
    wait("首个用户", lambda: api.call("GET", "/Startup/User"))
    api.call("POST", "/Startup/User", {"Name": "ci", "Password": "ci-pass"})
    api.call("POST", "/Startup/Complete")
    auth = wait("登录", lambda: api.call("POST", "/Users/AuthenticateByName", {"Username": "ci", "Pw": "ci-pass"}))
    api.token = auth["AccessToken"]
    uid = auth["User"]["Id"]

    plugins = api.call("GET", "/Plugins")
    mine = [p for p in plugins if p["Id"].replace("-", "").lower() == PLUGIN_ID.replace("-", "")]
    check(len(mine) == 1 and mine[0].get("Status") == "Active", "插件已加载且 Active", plugins)

    api.call("POST", "/Library/VirtualFolders?name=Movies&collectionType=movies&refreshLibrary=true&paths=%2Fmedia%2FMovies",
             {"LibraryOptions": {}})

    last_refresh = [time.time()]

    def grouped_movie():
        # 建库时如果向导自带的扫库还在跑，新库可能没被扫到：等待期间每 20 秒再触发一次全库扫描
        if time.time() - last_refresh[0] > 20:
            last_refresh[0] = time.time()
            api.call("POST", "/Library/Refresh")
        items = api.call("GET", f"/Items?userId={uid}&Recursive=true&IncludeItemTypes=Movie&Fields=MediaSources,Path")["Items"]
        for it in items:
            srcs = it.get("MediaSources") or []
            if len(srcs) == 2 and all(s.get("MediaStreams") for s in srcs):
                return it
        return None

    movie = wait("扫库并按文件名归成两个版本", grouped_movie, timeout=300, every=3)
    item_id = movie["Id"]
    print("条目", item_id, movie.get("Path"))
    check(movie["Path"].endswith("E2E Movie (2020).mkv"), "主版本（被点的条目）是原片", movie)
    src_id = next(s["Id"] for s in movie["MediaSources"] if s["Path"].endswith(".mkv"))
    out_id = next(s["Id"] for s in movie["MediaSources"] if s["Path"].endswith(".mp4"))

    def playback(direct, media_source_id=None):
        body = {"UserId": uid, "DeviceProfile": profile(direct), "MaxStreamingBitrate": 120000000,
                "AutoOpenLiveStream": False}
        if media_source_id:
            body["MediaSourceId"] = media_source_id
        r = api.call("POST", f"/Items/{item_id}/PlaybackInfo?userId={uid}", body)
        check(r.get("ErrorCode") is None, "PlaybackInfo 没有错误码", r)
        return r["MediaSources"]

    def set_switches(**values):
        cfg = api.call("GET", f"/Plugins/{PLUGIN_ID}/Configuration")
        for k, v in values.items():
            check(k in cfg, f"插件配置里有 {k}", cfg)
            cfg[k] = v
        api.call("POST", f"/Plugins/{PLUGIN_ID}/Configuration", cfg)
        now = api.call("GET", f"/Plugins/{PLUGIN_ID}/Configuration")
        check(all(now[k] is v for k, v in values.items()), f"开关已设为 {values}", now)

    def set_switch(on):
        # 服务端重排 = 总开关 + 服务端子开关
        set_switches(PreferDirectPlayVersion=on, PreferDirectPlayServerReorder=on)

    def web_switch():
        # 网页脚本每次改选前问的开关状态：不带登录信息取
        req = urllib.request.Request(api.base + "/TranscodeOffload/web/status")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"null"), r.headers.get("Cache-Control", "")

    def index_html():
        # 和浏览器一样取 /web/（File Transformation 只改写 /web/ 下的文件）
        req = urllib.request.Request(api.base + "/web/index.html", headers={"Accept-Encoding": "identity"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    # 1. 默认关：前提——原片放不了、成品能放，Jellyfin 仍把被点的原片排第一
    cfg = api.call("GET", f"/Plugins/{PLUGIN_ID}/Configuration")
    check(cfg.get("PreferDirectPlayVersion") is False and cfg.get("PreferDirectPlayServerReorder") is False
          and cfg.get("PreferDirectPlayWebScript") is False, "总开关和两个子开关默认都关", cfg)
    check(cfg.get("DefaultRenderPgsWebScript") is True, "默认 PGS 渲染开关默认开（M-815）", cfg)
    s = playback([MP4_H264])
    by_id = {x["Id"]: x for x in s}
    check(by_id[src_id]["SupportsDirectPlay"] is False and by_id[out_id]["SupportsDirectPlay"] is True,
          "测试设备：原片不能直放、成品能直放", summary(s))
    check(s[0]["Id"] == src_id, "开关关：Jellyfin 把被点的原片钉在第一（缺口复现）", summary(s))

    # 2. 打开开关
    set_switch(True)
    s = playback([MP4_H264])
    check([x["Id"] for x in s] == [out_id, src_id], "开关开：只有成品能直放 → 成品排第一", summary(s))

    s = playback([MP4_H264], media_source_id=src_id)
    check([x["Id"] for x in s] == [src_id], "带 MediaSourceId（用户手选原片）→ 只回原片，不改", summary(s))

    s = playback([MP4_H264, MKV_MPEG4])
    check(all(x["SupportsDirectPlay"] for x in s) and s[0]["Id"] == src_id, "都能直放 → 原片第一", summary(s))

    s = playback([])
    check(not any(x["SupportsDirectPlay"] for x in s) and s[0]["Id"] == src_id, "都不能直放 → 顺序不变（原片第一）", summary(s))

    # 3. 关回去立即恢复
    set_switch(False)
    s = playback([MP4_H264])
    check(s[0]["Id"] == src_id, "开关关回去：恢复 Jellyfin 原顺序", summary(s))

    def pgs_script():
        req = urllib.request.Request(api.base + "/TranscodeOffload/web/pgsdefault.js")
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8"), r.headers.get("Content-Type", ""), r.headers.get("Cache-Control", "")

    def check_pgs_in_head(html, what):
        check(html.count(PGS_MARKER) == 1, f"{what}：index.html 注入了一次默认 PGS 渲染脚本")
        at = html.find(PGS_TAG_START)
        head_end = html.lower().find("</head>")
        check(at >= 0 and head_end >= 0 and at < head_end, f"{what}：默认 PGS 渲染脚本在 <head> 里")
        check(html.find("<script") == at, f"{what}：默认 PGS 渲染脚本排在页面所有脚本之前（defer 按顺序执行，先于 jellyfin-web 自己的脚本）")

    # 4. 网页端：File Transformation 注入脚本
    if a.file_transformation:
        st = api.call("GET", "/TranscodeOffload/WebScript")
        check(st.get("FileTransformationFound") is True and st.get("Registered") is True and not st.get("Error"),
              "检测到 File Transformation 并已注册 index.html 改写", st)
        check(st.get("PgsDefaultEnabled") is True and st.get("Enabled") is False,
              "状态接口：默认 PGS 渲染在注入、选版本没注入", st)
        html = index_html()
        check(MARKER not in html, "网页子开关关着：index.html 没有注入选版本脚本")
        check_pgs_in_head(html, "默认配置")
        set_switches(PreferDirectPlayVersion=True, PreferDirectPlayWebScript=False, PreferDirectPlayServerReorder=True)
        check(MARKER not in index_html(), "只开总开关和服务端子开关：index.html 仍不注入")
        set_switches(PreferDirectPlayWebScript=True)
        html = index_html()
        check(MARKER in html and html.count(MARKER) == 1 and html.index(MARKER) < html.rindex("</body>"),
              "总开关 + 网页子开关都开：index.html 在 </body> 前注入了一次脚本")
        check_pgs_in_head(html, "两个网页脚本都开")
        st, cc = web_switch()
        check(st == {"Enabled": True} and "no-store" in cc, f"开关状态接口（匿名）回 Enabled=true、不缓存：{st} {cc}")
        set_switches(PreferDirectPlayVersion=False)
        check(MARKER not in index_html(), "总开关关掉：立即不再注入（不用重启）")
        st, _ = web_switch()
        check(st == {"Enabled": False}, f"总开关关掉：开关状态接口立即回 Enabled=false（已打开的页面据此停手）：{st}")
        set_switches(PreferDirectPlayVersion=True, PreferDirectPlayWebScript=False)
        st, _ = web_switch()
        check(st == {"Enabled": False}, f"只关网页子开关：开关状态接口回 Enabled=false：{st}")
        set_switches(PreferDirectPlayVersion=False, PreferDirectPlayWebScript=False, PreferDirectPlayServerReorder=False)

        # M-815：关掉默认 PGS 渲染 → 立即不注入、脚本接口回空；选版本照常；再打开恢复
        set_switches(DefaultRenderPgsWebScript=False, PreferDirectPlayVersion=True, PreferDirectPlayWebScript=True)
        html = index_html()
        check(PGS_MARKER not in html and html.count(MARKER) == 1, "关掉默认 PGS 渲染：不再注入它，选版本脚本照常注入")
        st = api.call("GET", "/TranscodeOffload/WebScript")
        check(st.get("PgsDefaultEnabled") is False and st.get("Enabled") is True, "状态接口：PGS 关、选版本开", st)
        set_switches(PreferDirectPlayVersion=False, PreferDirectPlayWebScript=False)
        check(PGS_MARKER not in index_html() and MARKER not in index_html(), "两个网页开关都关：index.html 原样")
        js, _, _ = pgs_script()
        check("localStorage" not in js and "subtitlerenderpgs" not in js, f"开关关着：PGS 脚本接口只回空注释：{js!r}")
        set_switches(DefaultRenderPgsWebScript=True)
        check_pgs_in_head(index_html(), "重新打开默认 PGS 渲染（不用重启）")
    else:
        st = api.call("GET", "/TranscodeOffload/WebScript")
        check(st.get("FileTransformationFound") is False and st.get("Registered") is False,
              "没装 File Transformation：报告未检测到、不注册", st)
        html = index_html()
        check(PGS_MARKER not in html and MARKER not in html, "没装 File Transformation：index.html 原样（默认 PGS 渲染开关开着也不注入）")

    st, _ = web_switch()
    check(st == {"Enabled": False}, f"收尾后开关状态接口回 Enabled=false：{st}")

    # 脚本本身不要求登录就能取到（index.html 在登录前加载它）
    req = urllib.request.Request(api.base + "/TranscodeOffload/web/directplay.js")
    with urllib.request.urlopen(req, timeout=30) as r:
        js = r.read().decode("utf-8")
        ctype = r.headers.get("Content-Type", "")
    check("pickDirectPlaySource" in js and "javascript" in ctype, f"匿名取脚本 200（{ctype}）")

    js, ctype, cc = pgs_script()
    check("applyDefault" in js and "subtitlerenderpgs" in js and "tow-pgs-default-v1" in js
          and "javascript" in ctype and "no-cache" in cc,
          f"默认 PGS 渲染开关开着：匿名取 PGS 脚本 200、不缓存（{ctype} / {cc}）")

    if a.container:
        logs = subprocess.run(["docker", "logs", a.container], capture_output=True, text=True, errors="replace")
        text = logs.stdout + logs.stderr
        check("按客户端能力选版本" in text and "调整顺序出错" not in text and "读取请求出错" not in text,
              "Jellyfin 日志里有过滤器的调整记录，没有过滤器自身的错误")

    print("全部通过")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print("FAIL", e, file=sys.stderr)
        sys.exit(1)
