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
色彩标记显式写（M-775）：HDR10 `-color_primaries bt2020 -color_trc smpte2084 -colorspace bt2020nc`，
SDR `-color_primaries bt709 -color_trc bt709 -colorspace bt709 -color_range tv`——不写的话 `c2.qti.hevc.encoder` 自己定
（平常是原色 unknown / smpte170m / 矩阵 GBR，偶尔写成 smpte2084，E08、E09 因此被判成 HDR10）。HDR10 这组参数还没在手机上用 HDR10 原片实测；
`-color_*` 只保证 mp4 的 `colr`，码流 VUI 还是编码器说了算：main10 SDR 下 `c2.qti.hevc.encoder` 会随机忽略 `-color_trc`
把传递特性写成 smpte2084（M-747 实测 12 次错 5 次）。所以 HEVC 成品同一趟再加码流过滤器改写 VUI（M-777）：
SDR `-bsf:v hevc_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0`，
HDR10 `-bsf:v hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9`；成品校验照旧兜底。
配置 `encoders.hevc.extra_args` 里原本对视频生效的码流过滤器（比如 `-bsf:v hevc_metadata=level=153`）不会被盖掉：
ffmpeg 同一条流命中多个 `-bsf` 时只用最后一个，worker 就取最后那条链原样保留、在后面接上色彩改写；被它盖掉的不会被重新启用。
这个过滤器接在 `hevc_mediacodec` 后面是否生效、HDR10 的 MDCV / CLL 是否保留，**还没在手机上实测**；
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
色彩标记、AAC 声道、时长误差 ≤ max(2s, 0.5%)），通过才改名为 `<成品名>.mp4`。色彩标记要求 SDR 原色 / 传递特性 / 矩阵都是 bt709，
HDR10 是 bt2020 / smpte2084 / bt2020nc；不合格的错误码：矩阵 GBR → `verify_color_gbr`，原色 unknown（或没有）→ `verify_color_unknown`，
其他不一致 → `verify_color_mismatch`（同时有几种时按这个顺序取第一个），其他规格问题 → `verify_failed`，都可重试。成品已存在 → `output_exists`；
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
  | 降速 `reduced` | 电池 ≥ 40°C、CPU ≥ 75°C、Thermal Status ≥ 1 | **只上报**（`progress.throttle = reduced`），ffmpeg 照常跑；降到电池 ≤ 38.5°C 且 CPU ≤ 70°C 且 Thermal Status = 0 才回 `none` |
  | 过热 | 电池 ≥ 43°C、CPU ≥ 85°C、Thermal Status ≥ 2（配置名沿用 `*_pause_c` / `status_pause`） | 持续 `hot_confirm_s`（30 秒）就停掉任务，`thermal`（可重试），调度服务重新排队；期间按 `reduced` 报 |
  | 硬上限 | CPU ≥ 95°C、Thermal Status ≥ 4 | 马上停掉任务，`thermal`（可重试） |

  **不再暂停 ffmpeg**：M-736 实测 `hevc_mediacodec` + ffmpeg 9.1 被 SIGSTOP / SIGCONT（原来的降速占空比 5 秒跑 / 5 秒停）
  十来个周期后卡死、不再恢复，原来的「暂停后续跑」不可用。运行中能安全降负载的办法只有结束进程（线程数只能在启动时定），所以过热就停、交回重排：
  - 停下后手机不接新任务，直到电池低于降速档、CPU 低于 75°C、Thermal Status = 0（和开跑前的门槛一样），凉下来再接；
  - 同一部片在这台手机上因过热被停过 N 次，再派过来时解码线程（`-threads` / `-filter_threads`）减为 `cpu.threads` 的 1/2^N，
    不低于 `min_threads`（`cpu.threads` 是 0 时按 CPU 核数算；`retry_threads_halving: false` 可关）。软解原片是主要热源，线程少了更凉、更慢；
  - 代价：停了要从头转，前面的进度白费。调度服务对 `thermal` 不计 `max_attempts`，但单独计次：同一任务过热停 `max_thermal_stops`（默认 3）次就失败、
    不再自动重排；同优先级里过热停过的往后排，单台手机时后面的片照样能派（见 SCHEDULER.md「重试」）。失败后要人工决定改阈值、加散热还是换片再重新提交。
  - 旧配置里的 `reduce_duty` / `duty_period_s` / `max_pause_s` 不再使用，留着不报错。

  `capabilities.device`（电池温度、电量、是否在充电、插电来源、CPU 温度、Thermal Status、档位、读数来源和是否过期）和 `progress.throttle` 都能在调度服务里看到。阈值全部可配。
  电池读数来自 `battery.read_cmd`（`dumpsys battery` 或 `termux-battery-status` 的输出），没配就读 sysfs；读不到 → `battery_unreadable`（不健康）。
- 设备读数来源和电量规则（M-747，配置 `device`）：
  - `source: "local"`（默认）：自己读，同上；`source: "push"`：不读本机（`battery` / `thermal` 的命令都不用，不要 root），只认调度服务推来的读数（`POST /v1/device`）。
  - **读数过期**：每份读数有一个截止点 = 收到时刻 + `stale_s`（90 秒）− 读数在源端的年龄；同一份采样重复推送不续期。还没有读数 → `device_unknown`，
    过了截止点 → `device_stale`，都不接任务；正在跑的任务在截止点之后 `thermal.poll_s`（10 秒）内中止（`device_stale`，可重试）。编码之后的校验、算哈希、上传也一样：进入每一步前马上看一次，读原片和校验成品的 ffprobe、算哈希和上传过程中每 `thermal.poll_s` 看一次（ffprobe 还没返回也会被杀掉中止，例如经 HTTP 读原片卡住），读数过期或电量到下限就中止（上传到一半中止时存储端丢掉没传完的临时文件，不留半个成品）。
    读不全的读数（例如电量是 null）不算新读数——读不到不当成「不热」或「电量够」。local 模式下本机读一次读全就算一份新读数。
  - **电量规则**（`min_level_start` / `min_level_stop` / `require_plugged`，默认不启用，手机部署 60 / 30 / true）：

    | 状态 | 条件 | 对外 | 正在跑的任务 |
    |---|---|---|---|
    | 冷启动 | 还没有读数 | healthy，不接，`device_unknown` | — |
    | 正常 | 读数新鲜、插电、电量 ≥ 60% | 接 | 照常跑 |
    | 电量不足 | 电量 < 60%（插电也算） | 不接，`battery_low:NN%` | ≤ 30% 就中止（`battery_low`，可重试） |
    | 拔电 | `plugged` 里没有 `ac` / `usb` | 不接，`unplugged` | 照常跑，≤ 30% 再中止 |
    | 读数过期 | 过了截止点 | 不接，`device_stale` | 中止（`device_stale`，可重试） |

    「插电」看 `plugged` 有没有 `ac` 或 `usb`，不看电流方向：acc 在 75–80% 主动停充（电流不在充电方向）照样算插电、照样接任务。
    调度服务对 `battery_low` / `device_stale` 不计失败次数，但同一任务中止 2 次就挂起（见 SCHEDULER.md「挂起」）。

- 看门狗：ffmpeg 的进度（`out_time`）和成品文件（大小、修改时间）`watchdog.stall_s`（默认 300 秒）都没变，就判卡死，停掉任务，
  `stalled`（可重试，计入调度服务的重试次数 `max_attempts`），错误信息写明停在第几秒、多久没动。看文件是为了收尾阶段（例如开了 `faststart`）
  `out_time` 不再变、文件还在写时不误判。`stall_s: 0` 关掉。
- 和 mobile-mcp 互斥：`pgrep -f mobilecli` 有结果就不接任务，跑的过程中出现就停（`preempted`，可重试）；
- 手动暂停：`touch ~/.local/state/tow/paused`，删掉恢复。
- 重启：状态在 `~/.local/state/tow/jobs.json`，重启时把没跑完的任务标成 `worker_restarted`（可重试）并删掉 `.part`。

**停 worker（运维注意，M-770）**：
- 收到 SIGTERM / SIGINT 后，worker 停止接单、关掉 HTTP 服务，然后退出（返回码 0）；只在空闲时停，不要靠它来中断正在跑的任务。M-770 之前，主线程停在没有超时的 `stop.wait()` 上，
  信号被内核交给子线程时，退出处理一直跑不到，`kill <pid>` 会卡住（M-747 在 mouse-mi-14 上碰到过，Python 3.14.10）。调度服务也有同样的问题。
- **含 M-770 修复的版本上线之前**，按下面的临时做法停 worker（看护循环 `tow-boot.sh` 和 `~/tow/STOP`、`~/tow/worker.pid` 在 k8s 仓库
  `deployment/media/transcode-offload/phone/`）：
  1. 确认空闲：调度服务 drain 已打开、`running=0`（以 `GET /v1/admin/drain` 的 `drained=true` 为准），手机上没有 ffmpeg 进程；
  2. `touch ~/tow/STOP`：必须在结束 worker 之前做，否则看护循环 10 秒后又会把 worker 拉起来；
  3. 亮屏解冻：HyperOS 在息屏约 5 秒后会冻结整个 Termux（cgroup `frozen 1`），看护循环被冻住时看不到 STOP，也不会退出；
  4. `<pid>` 取自 `~/tow/worker.pid`，先核对 `/proc/<pid>/cmdline` 确实是 `tow_worker.py`（读不到或对不上就停下，不 kill），再 `kill -KILL <pid>`。
     worker 已经空闲，强杀不会丢任务；之后确认进程已经没了、看护循环看到 STOP 后自己退出（日志 `supervisor … 退出（STOP）`）。

  修复上线后，第 4 步核对 PID 后改用普通的 `kill <pid>`（SIGTERM），约 1 秒内就会退出；几秒内没退出再 SIGKILL。第 1–3 步不变。
- **HyperOS 安全中心里关闭「自启动」，会把 com.termux 强行停掉**（M-747 实测：`am_kill … stop com.termux due to from process:com.miui.securitycenter`），
  worker 和看护循环会一起被杀掉，在途转码会被打断。所以关之前先打开 drain、等到 `drained=true`；关完之后马上手动把 worker 起起来
  （`~/tow/STOP` 存在时先删掉，再运行看护脚本），确认 `worker.pid` 是新进程、调度服务里这台手机回到 healthy，再取消 drain。

**未验证（没有实机测过，部署前要在手机上试）**：
- ~~MediaCodec 硬编下 SIGSTOP / SIGCONT 后能否续跑~~：M-736 已实测不行（十来个周期后卡死），温控已改成不暂停；
- 过热停下再重排、解码线程减半后，整片能不能在电池停充（约 45°C）之前转完；看门狗 300 秒在实机上是否合适；
- `taskset`、`nice` 在 Termux 里能不能用、对 ffmpeg 线程是否生效（toybox / util-linux 版本不同）；
- `-threads` 对 4K HEVC 10bit 软解的 CPU 占用和速度的影响；温控默认阈值是否能让电池保持在能充电的温度；
- 读电池温度的方式（`su -c dumpsys battery` / `termux-battery-status` / sysfs）在两台手机上哪个能用；
- SDR 编码器 `c2.qti.hevc.encoder`。

**部署（要 Owner 另批，这个 PR 不做）**：存储走 `http`（见上）；示例配置里的 `su` 命令（读温度、`dumpsys`、`pgrep`）都是 root 使用；
令牌放 `~/.config/tow/token`（600）。
在 Termux 里：`pkg install python ffmpeg`，把 `tow_api.py`、`tow_files.py`、`tow_worker.py`、`../api/openapi.json` 放到同一目录，
`python tow_worker.py --config ~/.config/tow/worker.json`。常驻方式（Termux:Boot / 前台会话）和端口放行另定。
