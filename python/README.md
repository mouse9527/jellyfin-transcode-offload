# Python 部分（只用标准库）

| 文件 | 内容 |
|---|---|
| `tow_api.py` | 共用：按 `api/openapi.json` 校验请求、能力匹配、HTTP 层（Bearer 鉴权、错误体）、客户端 |
| `contract_suite.py` | 契约测试，所有实现跑同一套 |
| `fake_backend.py` | 内存假后端（契约自检、调度服务测试、插件客户端的契约测试） |
| `tow_worker.py` | 手机 worker（Termux） |
| `tests/` | 单测和契约测试；`tests/fakes/` 是假 ffmpeg / ffprobe / 系统命令 |

测试只在 GitHub Actions 里跑：`cd python && python -m unittest discover -s tests -v`。

## 手机 worker（`tow_worker.py`）

一台手机同时只跑 1 个任务，忙的时候提交返回 503 `busy`（调度服务换另一台或排队）。

**命令从规格生成，不接受外来参数**（照 M-707 实测）：
`-c:v hevc_mediacodec -codec_name c2.qti.hevc.encoder.hdr -profile:v main10 -level:v h5.1 -bitrate_mode cbr -b:v 35000k -tag:v hvc1 -c:a aac -b:a 384k -ac 6 -map_chapters -1`；
分辨率超上限才缩放；音轨按语言优先级 → 默认轨 → 第一条。编码器名、level 写法在配置 `encoders` 里。
SDR 用的 `c2.qti.hevc.encoder` **没有实测过**（M-707 只测了 HDR10）。

**原片检查**：要 HDR10 而原片不是 HDR10、杜比视界 P5（没有 HDR10 兼容层）、要 SDR 而原片是 HDR，都直接失败
（`unsupported_source`，不可重试）——手机上不做色调映射。

**字幕（照 M-707：外挂）**：
- 原片内封的文本字幕（SubRip / ASS / mov_text / WebVTT）和 ffmpeg 编码同一次读盘一起抽成 `<成品名>.<语言>[.forced].srt|ass`；
- 原片旁边已有的外挂（`<原片名>.zh.srt` 这类）复制成 `<成品名>.zh.srt`；
- 图形字幕（PGS / VobSub）不 OCR，写进结果的 `skipped_subtitles`（`graphic_no_ocr`），由插件标出来；
- 同名外挂已经存在（例如人工放的 `.zh.srt`）就不覆盖。

**写文件**：先占位 `<成品名>.mp4.part`（`O_EXCL`），ffmpeg 写完后本地 ffprobe 校验（编码、profile、level、分辨率上限、
HDR10、AAC 声道、时长误差 ≤ max(2s, 0.5%)），通过才改名为 `<成品名>.mp4`。成品已存在 → `output_exists`；
别人的 `.part` 两小时内还在变 → `output_busy`（可重试），超过两小时没动当作残留删掉。失败、取消、重启都删掉本任务的 `.part`。
开跑前按码率估算空间，不够 → `no_space`。

**运行期保护**（`worker.example.json`）：
- 亮屏保活：任务期间 `keep_awake` —— M-707 实测息屏后编码会停住（0.12×），只有屏幕常亮能稳在约 1.7×。
  示例用 root：持 `/sys/power/wake_lock`、每 15 秒 `input keyevent 224` + `am start com.termux`，结束（含失败、取消）释放；
- 温度：CPU/GPU 传感器到 95°C、或 Thermal Status 和开跑时不同 → 立即停（`thermal`，可重试）；开跑前要低于 75°C；
- 和 mobile-mcp 互斥：`pgrep -f mobilecli` 有结果就不接任务，跑的过程中出现就停（`preempted`，可重试）；
- 手动暂停：`touch ~/.local/state/tow/paused`，删掉恢复。
- 重启：状态在 `~/.local/state/tow/jobs.json`，重启时把没跑完的任务标成 `worker_restarted`（可重试）并删掉 `.part`。

**部署（要 Owner 另批，这个 PR 不做）**：手机要先能用 NFS 挂 NAS（M-722），`allowed_roots` 指向挂载点；
示例配置里的 `su` 命令（wake lock、亮屏循环、读温度、`dumpsys`、`pgrep`）都是 root 使用；令牌放 `~/.config/tow/token`（600）。
在 Termux 里：`pkg install python ffmpeg`，把 `tow_api.py`、`tow_worker.py`、`../api/openapi.json` 放到同一目录，
`python tow_worker.py --config ~/.config/tow/worker.json`。常驻方式（Termux:Boot / 前台会话）和端口放行另定。
