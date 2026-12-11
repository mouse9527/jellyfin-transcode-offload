# 转码服务接口 v1

定义在 `openapi.json`（OpenAPI 3.1，JSON，方便只用标准库的实现直接读取并按它校验请求）。示例在 `examples/`。

## 约定
- **四个接口**：`GET /v1/capabilities`、`POST /v1/jobs`、`GET /v1/jobs/{id}`、`DELETE /v1/jobs/{id}`。
- **管理接口**（可选，目前只有调度服务实现）：`GET` / `POST` / `DELETE /v1/admin/drain`（暂停接单，见下面「drain」）。
- **鉴权**：全部要 `Authorization: Bearer <令牌>`；没有或不对一律 401 `unauthorized`。每个后端用自己的令牌（调用方 → 调度服务一份，调度服务 → 每台手机各一份）。
  管理接口用单独的**管理令牌**：调用方令牌访问管理接口回 403 `forbidden`，管理令牌访问其它接口也回 403；两个令牌不能相同（相同就拒绝启动）；没配管理令牌的实现对管理接口回 404。
- **声明式目标规格**：请求只写「要什么」（编码、profile、level、分辨率上限、HDR10/SDR、CBR/VBR 和码率、AAC 声道和码率、字幕方式），**不接受 ffmpeg 参数**；schema 里所有对象都是 `additionalProperties: false`，多一个字段就 400。
- **幂等**：`id` 由调用方生成。同一个 `id` 再提交同样的请求返回 200 和现有任务；请求不同返回 409 `id_conflict`。
- **取消未知 id 会封住它**：`DELETE` 一个还没有的 `id`，先记下这个 `id`（持久化，保留期同已结束任务）再回 **404 `fenced`**，之后用它提交一律 409 `id_conflict`。
  `fenced` 是明确的封号确认；普通的 404 `not_found`（还不会封号的旧版实现）不算，调用方不能据此认为「还在路上的旧提交」不会再入队。
  这样调用方在提交超时、结果不明时，用 `DELETE` 拿到 404 就能确认：那份还在路上的提交以后也不会入队。`GET` 的 404 没有这个保证。
- **能力**：目标超出 `capabilities` 声明（例如 level 6.1、码率超上限）返回 422 `unsupported_target`；暂时不能接（忙、过热、和 mobile-mcp 冲突）返回 503，`retryable: true`。
- **原片和成品放在哪（存储后端可替换）**：`capabilities.storage` 声明后端支持哪些方式，缺省等价于 `{source: [path], output: [path]}`。
  - `source.path`（或 `file://`）+ `output.directory`：后端能直接访问存储（将来能挂载 NAS 的机器）。路径是被调用方命名空间里的绝对路径；调用方（Jellyfin 插件）发 Jellyfin 看到的路径，调度服务按 ConfigMap 里的映射表换掉，再把结果路径换回来。
  - `source.uri`（`http(s)://`，必须支持 Range）+ `output.upload.url`：后端不能挂存储（小米 14 内核没有 NFS/SMB 客户端，M-728）。调度服务为每次派发生成一次性授权，原片从 HTTP 源读，成品在后端本地写好、校验后按下面的「存储协议」上传，由调度服务写进原片目录。原片文件名放在 `source.name`，原片旁的外挂字幕由调度服务列在 `source.external_subtitles`。
  - `source.duration_s`（可选，秒）：原片时长。调度服务按「时长 × 目标音视频码率」估算成品大小、派单前查空间，不转给 worker；不知道就不给（调度服务按配置的保守时长估）。它只是提示：同一个 `id` 重交时，调度服务比较请求**不看** `duration_s`（带不带、值不同都算同一份请求，以第一次给的片长为准；第一次没给、重交时给了就补记）。旧版调度服务（schema 里没有这个字段）回 400 时，插件去掉片长、用同一个 `id` 再交一次。
  - `path` / `uri` 二选一，`directory` / `upload` 二选一，否则 400。`nfs://` 等用户态方式 v1 不做（Termux 的 ffmpeg 不支持，M-728）。
- **成品**：写到 `<目录>/<basename>.mp4.part`（upload 方式下是后端本地目录），校验通过后改名为 `<basename>.mp4`（upload 方式下上传并由存储端放好）；外挂字幕写成 `<basename>.<语言>.<srt|ass|…>`。已存在的同名文件一律不覆盖。`DELETE` 取消并删掉 `.part`，不删已完成的成品。
- **设备状态和温控**：手机 worker 在 `capabilities.device` 报电池温度、电量、是否在充电、CPU 温度、Thermal Status 和温控档位（`none` / `reduced`）；调度服务在 `workers[].device` 原样转出。worker 不再暂停 ffmpeg（M-736：`hevc_mediacodec` 被 SIGSTOP 后会卡死），过热就停止任务（`thermal`，可重试）；`paused` 档和 `progress.paused_s` 保留在 schema 里只为兼容，当前实现不再报。ffmpeg 进度长时间不动的任务以 `stalled`（可重试）结束。`capabilities.ffmpeg_version` 只用于展示，能力按编码器是否可用判断。
- **状态**：`queued → running → verifying → succeeded | failed | cancelled`。失败带 `error.code` 和 `retryable`。

## drain（暂停接单）
- `POST /v1/admin/drain`（可带 `{"reason": "…"}`）打开，`DELETE` 关闭，`GET` 查状态；都回 `DrainStatus`，打开 / 关闭都是幂等的。运行中切换，不用重启。
- 打开后：新的 `POST /v1/jobs` 回 **503 `draining`，`retryable: true`**，带 `Retry-After`（秒）；同一个 id、同样的请求重交（取回已有任务）照常回 200。
  排队中的任务不再派出（含失败后重新排队的）；已派出的任务照常跑完。`capabilities.accepting = false`，`health_reasons` 里有 `draining`。
- **调用方**收到 `draining` 要当作「稍后用同一个 id 重交」，不算失败、不计次数。
- 打开的状态存在实现自己的库里，**重启后保持**（缩容再拉起不会立刻开始接单），要显式 `DELETE` 才恢复。
- `DrainStatus.idle`：`running`（已派出没结束）= 0、`dispatching`（发出了、结果还没确认的派发，包括服务重启前留下、还没向 worker 核对的）= 0、
  `uploads_in_progress`（正在往存储写的上传）= 0、`orphans`（worker 上待取消的旧任务：失联、取消后还没停下、派发结果不明）= 0。
  worker 上的任务要 worker 确认已到终态，或对 `DELETE` 回 404 `fenced`（id 已被封住，还在路上的旧提交也进不来）才放行；`GET` 的 404、`DELETE` 的普通 404 `not_found`（旧版 worker 不封号）都不算。
  派发结果没落库（例如写库失败）时待确认记录保留，下一轮向 worker 核对，之前不算空闲。`drained` = 打开且空闲：此刻没有任务在跑或在动存储，关闭之前也不会有新任务开始。
  `queued` 只报告，不影响空闲。`POST` 返回之后不会再有新任务入库或开始派发（和提交、派发用同一把锁）。

## 设备读数推送（可选接口，M-747）
- `POST /v1/device`（调用方令牌）：手机 worker 配 `device.source: "push"` 时，由调度服务把 phone-metrics 的读数推过来（`DeviceReport`）。
  没实现或没开推送的后端回 404。回 `DeviceAck`：`accepted`（是不是一份新读数）、`reason`（`not_newer` / `incomplete:<缺的项>`）、`stale_in_s`、当前 `device`。
- **唯一截止点**：只有 `collected_at` 比上一份晚、判断要用的项都在的读数才收下，截止点 = worker 收到的时刻 + `stale_s`（90）− `age_s`。
  只用 worker 本机的单调时钟和读数年龄，不比较两边的时钟。同一份采样重复推送不续期；`age_s ≥ stale_s` 收到就算过期。
- worker 的状态（`capabilities.health_reasons`）：还没有读数 `device_unknown`；过了截止点 `device_stale`；电量 < `min_level_start` `battery_low:NN%`；
  没插电（`plugged` 里没有 `ac` / `usb`，不看电流方向）`unplugged`。这几种都是 healthy、不接任务。
- 跑的过程中：过了截止点就中止（`device_stale`），电量 ≤ `min_level_stop` 就中止（`battery_low`），都可重试；拔电不中止。编码结束后的校验、算哈希和上传同样守住这两条（上传到一半中止时存储端丢掉没传完的临时文件）。
- `DeviceStatus` 新增可选字段 `plugged`（供电来源数组，空 = 没插电，null = 不知道）、`source`（`local` / `push`）、`collected_at`、`stale`。

## 挂起（调度服务，M-747）
- 同一任务因 `battery_low` / `device_stale` 中止到上限次数就挂起：**`state` 仍是 `queued`**（状态枚举不变），另带可选字段 `hold: {reason, since, stops}`。
  不认识 `hold` 的调用方照排队处理即可。挂起的任务不会自动派出，要管理员 `DELETE /v1/admin/holds/{id}` 放回；`GET /v1/admin/holds` 列清单。
- 读数转发的状态和暂停 / 恢复推送：`GET /v1/admin/workers`、`DELETE` / `POST /v1/admin/workers/{name}/push`（见 python/SCHEDULER.md）。

## 错误码
| code | HTTP / 场景 | retryable |
|---|---|---|
| `unauthorized` | 401 | 否 |
| `bad_request` | 400：schema 不符、JSON 坏 | 否 |
| `not_found` | 404 | 否 |
| `fenced` | 404 | 否 |
| `id_conflict` | 409 | 否 |
| `unsupported_target` | 422 | 否 |
| `forbidden` | 403：令牌有效但身份不对（调用方令牌访问管理接口，或反过来） | 否 |
| `busy` / `unhealthy` | 503 | 是 |
| `draining` | 503：暂停接单（drain），稍后用同一个 id 重交，不算失败 | 是 |
| `path_not_mapped` / `path_not_allowed` | 400 / 任务失败：路径不在映射表或允许目录内 | 否 |
| `source_missing` / `unsupported_source` | 任务失败：原片不在、原片规格做不到（例如杜比视界 P5 要 HDR10、SDR 片要 HDR10） | 否 |
| `source_changed` | 任务失败：原片大小和提交时给的 `size_bytes` 不一致（排队期间被替换） | 否 |
| `source_unreachable` | 任务失败：HTTP 源连不上 / 读到一半断了 | 是 |
| `upload_failed` | 任务失败：成品上传失败（断线、哈希不一致；授权被收回时不可重试） | 是 |
| `output_exists` | 任务失败：成品已存在 | 否 |
| `output_busy` | 任务失败：`.part` 正在被别的任务写 | 是 |
| `no_space` | 任务失败：输出目录空间不够 | 是 |
| `ffmpeg_failed` / `verify_failed` | 任务失败：编码失败 / 成品校验不过 | 是 |
| `verify_color_gbr` / `verify_color_unknown` / `verify_color_mismatch` | 任务失败：成品色彩标记不对——矩阵是 GBR / 原色 unknown 或没有 / 原色、传递特性、矩阵和目标不一致（SDR 要 bt709 ×3，HDR10 要 bt2020、smpte2084、bt2020nc）。几种同时出现时按这个顺序取第一个；和 `verify_failed` 一样计失败次数 | 是 |
| `stalled` | 任务失败：ffmpeg 进度长时间不动（看门狗判卡死，已停止） | 是 |
| `thermal` / `preempted` | 任务失败：过热持续或到硬上限（worker 已停止任务，不暂停） / 被 mobile-mcp 抢占 | 是 |
| `battery_low` / `device_stale` | 任务失败：电量到下限 / 设备读数过期（worker 已停止任务）；调度服务不计失败次数，但同一任务到上限次数就挂起 | 是 |
| `worker_lost` / `worker_restarted` | 任务失败：失联 / worker 重启 | 是 |
| `cancelled` | 被取消 | 否 |

## 存储协议（HTTP 源 + 上传）
实现在 `python/tow_files.py`（服务端在调度服务里跑，客户端在 worker 里用）。URL 里的令牌是每次派发生成的 48 位十六进制随机串，URL 本身就是授权，任务结束即收回；日志只记前 6 位。

| 请求 | 用途 | 回应 |
|---|---|---|
| `GET` / `HEAD .../<令牌>/source` | 原片，支持单段 `Range` | 200 / 206；416；404（授权没了或原片不在，`X-Tow-Status` 说明） |
| `GET .../<令牌>/sub/<序号>` | 原片旁的外挂字幕 | 200 / 404 |
| `HEAD .../<令牌>/out/<文件名>` | 上传前预检 | `X-Tow-Status`: `absent` / `exists` / `bad_name` / `unknown_grant` |
| `PUT .../<令牌>/out/<文件名>` | 上传成品或外挂字幕；必须带 `Content-Length`、`X-Content-SHA256` | 201 `{path, size_bytes, sha256}`；409 已存在；422 哈希不一致；507 空间不够；404 授权没了 |

- 文件名只能是 `<basename>.mp4` 或 `<basename>.<后缀>.<srt|ass|ssa|vtt>`。
- 服务端先写同目录下的隐藏临时文件（点开头，Jellyfin 不扫），大小和 SHA-256 都对上才用硬链接原子地放到最终名字（已存在就 409，不覆盖）。存储不支持硬链接（包括服务端的 Python 没有 `os.link`，例如 Android / Termux 构建）时上传失败（500 `upload_failed`，不可重试），不退回「检查不存在 + rename」（两步之间放进来的同名文件会被覆盖）。
- 发布和撤销互斥：发布时再查一次授权（和撤销用同一把锁），授权已收回（任务取消、换机）就只删临时文件，回 410 `upload_failed`（不可重试），不发布、不登记。
- v1 不支持断点续传：上传中断就整份重传（worker 有限次重试，用完按 `upload_failed` 失败、可重试）。

## 契约测试
`python/contract_suite.py`：任何实现都跑同一套（鉴权、能力 schema、提交/幂等/冲突、拒绝 ffmpeg 参数和不合法请求、超能力 422、404、跑完、取消）。
有管理接口的实现（设置 `admin_token`）再跑 drain 一组：管理令牌和调用方令牌互不通用、drain 时新提交 503 `draining` 而幂等重交 200、关闭后恢复、跑着的任务算不空闲。
本 PR 用内存假后端（`python/fake_backend.py`）自检；手机 worker 和调度服务的 PR 各自接上这套。
