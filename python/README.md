# Python 部分（只用标准库）

| 文件 | 内容 |
|---|---|
| `tow_api.py` | 共用：按 `api/openapi.json` 校验请求、能力匹配、HTTP 层（Bearer 鉴权、错误体）、客户端 |
| `contract_suite.py` | 契约测试，所有实现跑同一套 |
| `fake_backend.py` | 内存假后端（契约自检、调度服务测试、插件客户端的契约测试） |
| `tow_files.py` | 存储协议：HTTP 源（Range）+ 上传（大小 + SHA-256、不覆盖），服务端给调度服务、客户端给 worker |
| `tow_worker.py` | 手机 worker（Termux） |
| `tests/` | 单测和契约测试；`tests/fakes/` 是假 ffmpeg / ffprobe / 系统命令 |

测试只在 GitHub Actions 里跑：`cd python && python -m unittest discover -s tests -v`。

## 手机 worker（`tow_worker.py`）

一台手机同时只跑 1 个任务，忙的时候提交返回 503 `busy`（调度服务换另一台或排队）。

**存储后端（可替换，`capabilities.storage` 里声明）**：
- `path`：`allowed_roots` 非空时开。原片、成品都是本地路径——给将来能挂 NAS 的机器用；
- `http`：`storage.http: true` 时开。原片是调度服务给的 HTTP 源（ffmpeg 直接读 URL，带 `-reconnect` 断线重连），
  成品写在 `storage.staging_dir`，本地校验通过后按存储协议上传（先外挂字幕、后成品；每个文件算 SHA-256，存储端核对大小和哈希；
  断了整份重传，最多 `upload_retries` 次）。存储端已有同名成品 → 开跑前就 `output_exists`；授权被收回（调度服务那边取消了）→ 不可重试。
  **小米 14 走这个**：内核没有 NFS/SMB 客户端，Termux 的 ffmpeg 也不支持 nfs/smb（M-728）。v1 不在 Termux 里装用户态 NFS/SMB。

**工具**：启动后探测 `ffmpeg -version`（报在 `capabilities.ffmpeg_version`，两台手机 8.1.2 / 9.1 都行）和 `ffmpeg -encoders`；
不按版本号判断，缺 `hevc_mediacodec` 就 `encoder_missing:hevc_mediacodec`（不健康）。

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
- 保活钩子：任务期间（编码 + 上传）执行 `keep_awake` 的 `start_cmds` / 每 `loop_s` 秒 `loop_cmds` / `stop_cmds` ——
  M-707 实测息屏后编码会停住（0.12×）。**具体命令部署前另批，示例里留空**；M-707 用过的做法是 adb shell 身份亮屏循环，
  或 root 持 `/sys/power/wake_lock` + `input keyevent 224` + `am start com.termux`；
- CPU 限制（Owner 2026-12-10）：`cpu.threads` → ffmpeg `-threads` / `-filter_threads`（软解原片的线程数，硬编不受影响）；
  `cpu.nice` → 用 `nice -n` 启动；`cpu.affinity` → 用 `taskset -c` 绑核（示例 `0-6`：骁龙 8 Gen 3 不用 7 号超大核）。
  都在 Termux 应用权限内，不要 root；命令找不到就跳过并记日志；
- 温控（Owner 2026-12-10：以电池温度为准，同时看 CPU 温度和 Thermal Status；电池长时间高于 45°C 会停充）：

  | 档位 | 进入条件（任一） | 动作 |
  |---|---|---|
  | 降速 `reduced` | 电池 ≥ 40°C、CPU ≥ 75°C、Thermal Status ≥ 1 | 按占空比跑：每 10 秒跑 5 秒、停 5 秒（SIGSTOP / SIGCONT） |
  | 暂停 `paused` | 电池 ≥ 43°C、CPU ≥ 85°C、Thermal Status ≥ 2 | SIGSTOP 整个 ffmpeg 进程组 |
  | 继续 | 电池 ≤ 38.5°C 且 CPU ≤ 70°C 且 Thermal Status = 0 | 先回降速档，再回不限（滞回，避免来回跳） |
  | 停止 | CPU ≥ 95°C、Thermal Status ≥ 4、暂停超过 30 分钟 | 停掉任务，`thermal`（可重试），调度服务重新排队 |

  开跑前电池要低于降速档、CPU 低于 75°C、Thermal Status = 0。暂停时任务仍是 `running`，`progress.throttle` / `paused_s` 和
  `capabilities.device`（电池温度、电量、是否在充电、CPU 温度、Thermal Status、档位）都能在调度服务里看到。阈值全部可配。
  电池读数来自 `battery.read_cmd`（`dumpsys battery` 或 `termux-battery-status` 的输出），没配就读 sysfs；读不到 → `battery_unreadable`（不健康）。

  **为什么 v1 用「暂停后续跑」**：一部 4K 片要转一个多小时，停了重来白费前面的进度；SIGSTOP 不需要编码器配合，暂停期间 HTTP 源断开由
  `-reconnect` 续上。兜底：暂停超过 `max_pause_s` 或续跑后 ffmpeg 出错，就按「停止后重新排队」处理（`thermal` / `ffmpeg_failed`，都可重试）。
- 和 mobile-mcp 互斥：`pgrep -f mobilecli` 有结果就不接任务，跑的过程中出现就停（`preempted`，可重试）；
- 手动暂停：`touch ~/.local/state/tow/paused`，删掉恢复。
- 重启：状态在 `~/.local/state/tow/jobs.json`，重启时把没跑完的任务标成 `worker_restarted`（可重试）并删掉 `.part`。

**未验证（没有实机测过，部署前要在手机上试）**：
- MediaCodec 硬编（`hevc_mediacodec`）下用 SIGSTOP 暂停几分钟到几十分钟后再 SIGCONT，编码能不能接着跑、成品是否完整；
- `taskset`、`nice` 在 Termux 里能不能用、对 ffmpeg 线程是否生效（toybox / util-linux 版本不同）；
- `-threads` 对 4K HEVC 10bit 软解的 CPU 占用和速度的影响；温控默认阈值是否能让电池保持在能充电的温度；
- 读电池温度的方式（`su -c dumpsys battery` / `termux-battery-status` / sysfs）在两台手机上哪个能用；
- SDR 编码器 `c2.qti.hevc.encoder`。

**部署（要 Owner 另批，这个 PR 不做）**：存储走 `http`（见上）；示例配置里的 `su` 命令（读温度、`dumpsys`、`pgrep`）都是 root 使用；
令牌放 `~/.config/tow/token`（600）。
在 Termux 里：`pkg install python ffmpeg`，把 `tow_api.py`、`tow_files.py`、`tow_worker.py`、`../api/openapi.json` 放到同一目录，
`python tow_worker.py --config ~/.config/tow/worker.json`。常驻方式（Termux:Boot / 前台会话）和端口放行另定。
