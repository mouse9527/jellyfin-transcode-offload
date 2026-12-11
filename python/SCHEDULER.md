# k8s 调度服务（`tow_scheduler.py`）

接口 v1 的聚合实现：对调用方（Jellyfin 插件）就是一个转码服务，对内把任务派给手机 worker（同一个接口）。只用标准库，
集群里跑 `python:3.13-slim` + ConfigMap（清单在 `mouse9527/k8s` 的 `deployment/media/`），不用自建镜像。

| 行为 | 做法 |
|---|---|
| 并发 | 每台手机 1 个：只派给健康、`accepting`、本服务没有派过活、也没有待取消旧任务的 worker；总并发 = 启用的 worker 数 |
| 健康检查 | 每 `health_s`（60s）`GET /v1/capabilities`；能力声明存库，手机离线时仍按上次的能力判断 422 |
| 选机 | 能做这个目标的空闲 worker 里，优先没在这部片上失败过的；只剩失败过的也派（单台降级）；都离线就排队 |
| 重试 | worker 报可重试失败就重新排队、换机；`ffmpeg_failed` / `verify_failed` / `verify_color_*` / `stalled`（worker 看门狗判卡死）等计次数（`max_attempts`=3），`thermal`、`battery_low`、`device_stale`、`preempted`、`worker_lost`、`worker_restarted`、`busy`、`output_busy`、`no_space` 不计；不可重试的直接失败。`thermal` 另外单独计次：同一任务因过热被停 `max_thermal_stops`（默认 3，0 = 不限）次就失败、不再自动重排（worker 过热会停掉任务从头转，不设上限一部总转不完的长片会一直重排）；同优先级里过热停过的往后排，停过次数少的先派，所以单台手机时后面的片不会被它一直挡住。改任务状态和写过热计数在同一个 SQLite 事务里，中途失败或重启都不会漏计、也不会重复计 |
| 失联 | 跑着的任务 `lost_after_s`（15 分钟）查不到就重新排队，旧任务记进「待取消」，worker 回来后先 `DELETE` 掉、确认停下（终态或 404）再派新活。派发超时 / 断线 / 5xx（结果不明）同样记进「待取消」 |
| 存储方式 | 按 worker 配置 `storage`：`path`（worker 自己挂 NAS，走下一行的路径映射）或 `http`（worker 不挂 NAS，见下面「http 存储方式」）。worker 能力里没有对应的 `storage.source` 就判不健康（`storage_mismatch:<方式>`）。调用方只能用 `source.path` / `output.directory`，传 `uri` / `upload` 回 422 |
| 设备状态 | worker 能力里的 `device`（电池 / CPU 温度、电量、充电、插电来源 `plugged`、读数来源和是否过期、温控档位）和 `ffmpeg_version` 原样转进 `capabilities.workers[]`，插件队列页显示 |
| 读数转发 | worker 配了 `metrics_url`（phone-metrics 的 `/api/v1/phones/<名字>`）就每 `metrics.poll_s`（15s）取一次，新鲜的推给 worker（`POST /v1/device`）。失败只记日志和状态。见下面「读数转发」 |
| 电源 / 读数中止 | `battery_low`、`device_stale` 不计失败次数，但单独计次（`power_aborts`）：排序时和过热次数相加，同优先级里被打断少的先派；同一任务到 `max_power_aborts`（默认 2，0 = 不挂起）次就**挂起**：不再自动派，对外仍是 `queued`，另带 `hold`；管理接口放回。见下面「挂起」 |
| 空间 | `space.min_free_bytes` > 0 时，派单前看成品目录（按 `local_path_map` 映射成本服务的挂载路径）的剩余空间：要 ≥ 门槛 + 预估成品大小，不够或查不了就留在队里，每 `log_every_s` 记一次日志。部署用 1 TiB。预估成品大小 = 片长 × 目标音视频码率之和 × 1.05（和 worker 开跑前的估算同一个公式）；片长用请求里的 `source.duration_s`（插件从 Jellyfin 条目带过来），请求没给就按 `space.unknown_duration_s`（默认 14400 秒 = 4 小时）估，宁可多留。不用原片大小：目标码率可能比原片高（低码率原片转 35 Mbps 时成品比原片大）。`duration_s` 只给调度服务用，不转给 worker |
| 路径映射 | `path_map` 最长前缀：`/media/videostation` ↔ `/mnt/nas/VideoStation`（可按 worker 覆盖）；`..` 跳出映射目录的路径拒绝；映射不了 400 `path_not_mapped` |
| 优先级 | `priority` 大的先派，其次按提交时间 |
| 暂停 / 时间窗 | 配置 `paused: true` 只排队不派（改了要重启，也不挡提交）；`dispatch_windows: ["00:00-08:00"]` 只在窗口内派（本地时间，容器 `TZ=Asia/Shanghai`） |
| drain（暂停接单） | 管理接口运行中切换：不接新提交（503 `draining`）、不派单、跑着的照常跑完；存库，重启后保持；报是否空闲。见下面「drain」 |
| 持久化 | SQLite（`/state/scheduler.sqlite3`，local PV，不放 NAS）；重启后接着跟踪 |
| 取消 | 调用方 `DELETE` → 排队中的直接取消；已派出的同步 `DELETE` worker，连不上、或 worker 返回时还没停下就记进「待取消」 |

## http 存储方式（M-728 之后的默认）

小米 14 的内核没有 NFS / CIFS 客户端，手机挂不了 NAS（M-728），所以由本服务代读代写（2026-12-10 Mika 转定的方案：
集群侧 HTTP 源 + 手机本地写 + 传回，集群写 NAS）：

1. 派发时生成一次性授权（`grants` 表，随机令牌只用于这一次派发），请求改写成
   `source.uri = <files.base_url>/files/v1/<令牌>/source`（支持 Range，手机的 ffmpeg 直接读）、`source.name`、
   `source.external_subtitles`（原片旁的 `<原片名>.*.srt|ass|ssa|vtt`，`sub/<序号>`）和 `output.upload.url = …/out/`；
2. 手机在自己的存储上转码、校验，再把外挂字幕和成品 `PUT` 回来（`Content-Length` + `X-Content-SHA256`）；本服务写隐藏临时文件、
   核对大小和 SHA-256、不覆盖地放进原片目录（硬链接，NAS 不支持就 `rename` 兜底），返回存储端路径；
3. worker 报成功时，本服务核对授权记录里确实收到了同名同大小的成品，否则按 `upload_failed`（可重试）处理，不认成功；
4. 授权只对「这个任务当前的派发」有效：调用方一发取消（`cancel_requested` 置位，早于等手机的取消 RPC）、失联换机、失败重排后立即失效（不等下一轮收回）。发布（放文件 + 登记提交）
   在库锁里再查一次授权，和改任务状态互斥：取消或换机之后还在传的旧请求只会删掉临时文件（410），不发布、不登记；
5. 发布只用硬链接（目标已存在时原子地失败）；NAS 不支持硬链接时上传失败，不退回 rename；
6. 派发结束后下一轮把授权标成已收回，收回超过一天的记录删除。

| 配置 | 含义 |
|---|---|
| `files.enabled` / `listen` / `port` | 文件端口（默认 8081），和接口端口分开，只给手机用 |
| `files.base_url` | 手机访问文件端口的地址（集群里是 node2 的 NodePort） |
| `files.space_margin_bytes` | 上传前要求目标目录至少还剩成品大小 + 这么多空间，不够回 507 `no_space` |
| `local_path_map` | 调用方路径 → 本服务挂载路径（`[{"caller": …, "local": …}]`）；空表示两边路径一样（集群里本服务把影片挂在和 Jellyfin 相同的 `/media/videostation`） |

文件端口不走调用方令牌：URL 里的一次性令牌就是授权，只对这次派发的原片、字幕和 `<basename>.mp4` / `<basename>.<语言…>.<字幕后缀>` 有效，
不能覆盖已有文件，派发结束即失效。日志里只打令牌前 6 位。

worker 的派发 id 是 `<任务 id>.d<第几次派发>`，`Job.attempts` 是派发次数，`assigned_to` 是手机名。

令牌：调用方 → 调度服务一份（`TOW_CALLER_TOKEN`），调度服务 → 每台手机各一份（`TOW_WORKER_TOKEN_*`），管理令牌一份（`TOW_ADMIN_TOKEN`，
只给运维脚本，不给 Jellyfin），都从 k8s Secret 以环境变量注入。没配 `TOW_ADMIN_TOKEN` 时管理接口不开（404）；管理令牌和调用方令牌相同则拒绝启动。

## drain（暂停接单，M-747）

给片库整理（M-724）这类要暂时停掉所有 NAS 写入者的操作用。和配置里的 `paused` 不同：drain 运行中切换、不用重启，而且连提交一起挡。

| 接口（管理令牌） | 作用 |
|---|---|
| `POST /v1/admin/drain`，可带 `{"reason": "M-724 批 D"}` | 打开。返回之后不会再有新任务入库、不会再开始新的派发（提交和派发在同一把库锁里查 drain）。已经打开时不改起始时间和原因 |
| `GET /v1/admin/drain` | 状态：`draining`、`since`、`reason`、`idle`、`drained`、`running`、`dispatching`、`uploads_in_progress`、`queued`、`orphans`、`active_jobs` |
| `DELETE /v1/admin/drain` | 关闭，恢复接单和派单（排队中的任务接着派） |

- 打开期间：新提交回 503 `draining`（`retryable: true`，`Retry-After: 600`，可用 `drain_retry_after_s` 改）；插件把它当「稍后用同一个 id 重交」，不算失败。
  同一个 id、同样请求的重交（插件取回已有任务）照常 200。查询、取消照常。
- 不派单：排队中的不派；跑着的任务失败后重新排队的也不派；跑着的任务照常跟踪、跑完、写回 NAS。
- 空闲 `idle` 要下面四项都为 0，**手机上的任务只有在手机确认已到终态、或明确确认没有这个任务并已封号（`DELETE` 回 404 `fenced`）之后才放行**：

  | 字段 | 含义 |
  |---|---|
  | `running` | 已派出没结束的任务（running / verifying） |
  | `dispatching` | 发出了、结果还没确认的派发。每次派发先写库（`pending_dispatches`），手机回应**并且结果落库之后**才删；中途抛异常（写库失败等）记录保留。服务在派发途中重启（手机已接单、还没记下 running）时记录也留着。没确认的记录每轮（含启动后第一轮）逐条问手机：GET 到 → 接管成 running 接着跟踪（不重派）；GET 404 → 再发 `DELETE`，回 404 `fenced` 才算确认没有（手机封住这个 id，还在路上的原提交之后到也是 409），删记录、收回授权；问不到、或只回普通 404 `not_found`（旧版 worker 不封号）→ 转成待取消（下一行） |
  | `uploads_in_progress` | 文件端口正在往 NAS 写的上传 |
  | `orphans` | 手机上待取消的旧任务：失联换机（手机可能还在转）、调用方取消后手机还没停下（worker 收到取消最多等 30 秒就返回）、派发结果不明（超时、断线、5xx）。先发一次取消，之后每轮用 GET 核对（`orphan_recancel_s` 没停再发取消），手机确认终态、或对 `DELETE` 回 404 `fenced` 才移除（GET 404 时补发 `DELETE` 再判断；普通 404 `not_found` 不算，见下面「旧版 worker」）。不分存储方式 |

  `drained` = 打开且空闲。手机一直连不上时，`orphans` 不会清零、`drained` 一直是 false——这是故意的；确认手机已经关机或任务已停时，
  人工处置的出口是把这台手机从 ConfigMap 的 `workers` 里去掉并重启调度服务（drain 状态会保留），它的待取消记录随之移除。
- **旧版 worker**（还不会封号，`DELETE` 未知 id 只回普通 404 `not_found`）：调度不认这个 404，相关的待取消记录一直留着，`drained` 一直是 false，
  日志每个任务记一次「回了普通 404、没有确认封号」。两台手机要和调度服务一起升级；某台升级失败或单独回滚时，drain 会一直不放行（不会误报空闲），
  处置是把它升级到新版（下一轮就会收到 404 `fenced` 放行），或确认手机上没有在跑后按上面的人工出口把它从 `workers` 里去掉。
- 持久化：存在 SQLite 的 `settings` 表，重启后仍是打开的（日志会打一行「drain 仍然打开」）；只有 `DELETE` 才关。

### 片库整理脚本（M-724）怎么用

调度服务只在集群内（`transcode-offload.media.svc:8080`，NetworkPolicy 只放 Jellyfin）。脚本在 master 上跑，经 port-forward 访问；
管理令牌放在 Secret `media/transcode-offload-tokens` 的 `admin-token`（部署时新加这个 key，并在 Deployment 里注入成 `TOW_ADMIN_TOKEN`，
Jellyfin 那边不挂），脚本现读现用，不落盘、不进日志。

**port-forward 绑定的是当时的那个 Pod**：缩容到 0 时它会断，拉起来的是新 Pod，必须重新建立转发并确认能连上，才能继续查状态、取消 drain。
所以把「建立并验证转发」写成函数，每次要访问调度服务前（第 1 步、拉起之后、中断后的恢复）都调用：

```sh
K="kubectl --context mouse -n media"
PORT=18080
TOW=http://127.0.0.1:$PORT
AUTH="Authorization: Bearer $($K get secret transcode-offload-tokens -o jsonpath='{.data.admin-token}' | base64 -d)"

pf_up() {    # 结束旧转发 → 等 Deployment READY → 对当前 Pod 建转发 → 用管理接口验证；任何一步不成就返回非零
  [ -n "${PF_PID:-}" ] && kill "$PF_PID" 2>/dev/null; wait "${PF_PID:-}" 2>/dev/null; PF_PID=
  $K rollout status deploy/transcode-offload --timeout=120s || return 1
  $K port-forward deploy/transcode-offload "$PORT:8080" >/dev/null 2>&1 & PF_PID=$!
  for _ in $(seq 1 30); do
    curl -fsS -m 3 -H "$AUTH" "$TOW/v1/admin/drain" >/dev/null 2>&1 && return 0
    kill -0 "$PF_PID" 2>/dev/null || return 1      # 转发进程退出了
    sleep 1
  done
  return 1
}
trap '[ -n "${PF_PID:-}" ] && kill "$PF_PID" 2>/dev/null' EXIT

# 1. 建转发并验证 → 打开 drain（幂等）。返回 200 且 draining=true 才继续；404 = 线上没有管理接口或没配管理令牌 → 停下，什么都不动
pf_up || exit 1
curl -fsS -X POST -H "$AUTH" -H 'Content-Type: application/json' -d '{"reason":"M-724 批 D"}' "$TOW/v1/admin/drain"

# 2. 轮询到 .drained == true（running、dispatching、uploads_in_progress、orphans 都为 0；不要求 queued 为 0）
#    不要自己用「running == 0」判断：正在派（dispatching）和手机上没停下的旧任务（orphans）时 running 也是 0
#    有任务在跑时要等它转完（4K 一部一个多小时）；超时（例如 3 小时）就停下，不缩容，drain 保持打开，由人决定
curl -fsS -H "$AUTH" "$TOW/v1/admin/drain"

# 3. 缩容调度服务（和 downloader 一样按现有 wp_* 流程，留底副本数）→ 这时转发会断，正常 → 做 NAS 整理 → 拉起
# 4. 拉起后：pf_up 对新 Pod 重建转发并验证，再查：draining 仍是 true（持久化），drained == true
pf_up || exit 1
curl -fsS -H "$AUTH" "$TOW/v1/admin/drain"
# 5. 关闭 drain，恢复接单；再 GET 一次确认 draining == false
curl -fsS -X DELETE -H "$AUTH" "$TOW/v1/admin/drain"
```

失败时：
- 第 1 步失败（转发建不起来、连不上、401/403/404）：不缩容，什么都不动，报错退出。
- 第 2 步超时：不缩容；drain **保持打开**（插件那边只是等重试，不算失败），报出 `active_jobs`、`orphans` 交给人决定：等它跑完，
  或在插件页取消那部片后重跑脚本；`orphans` 不归零通常是某台手机连不上，处置见上面。如果决定放弃这次整理，执行第 5 步关闭 drain（转发还是第 1 步那个，没断）。
- 第 3 步失败或中途中断：drain 保持打开，调度服务即使被别人拉起也不会接单或派单。恢复路径：按脚本的状态文件重跑 `release` / `rollback`
  把调度服务拉起 → **`pf_up` 对新 Pod 重建转发并验证**（旧转发早已随旧 Pod 断开，不能复用）→ 查状态确认 `draining=true` →
  执行第 5 步。**只要第 5 步没执行，就一直不接单**——这是故意的，宁可多等，不在整理中途开始写 NAS。
- 第 4 步 `pf_up` 失败（新 Pod 没 READY、转发起不来）：不取消 drain，退出码非零，交人处理；人工恢复同样是先 `pf_up` 再第 5 步。
- 第 5 步失败：调度服务一直不接单（插件每 10 分钟重交一次，不算失败），重跑 `pf_up` 和第 5 步即可。脚本退出码非零，提醒人处理。

drain 挡不住的：直接 `kubectl exec` 进调度服务改库、或手动往 NAS 写文件。手机上的 worker 自己不知道 drain（drain 只在调度服务），
它只能经调度服务的一次性授权读写 NAS；手机上可能还在跑的任务都算在 `dispatching` / `orphans` 里，确认之前不报空闲。

## 读数转发（M-747）

手机 worker 配 `device.source: "push"` 时不读本机传感器（不要 root），只认调度服务推来的读数。调度服务按 `workers[].metrics_url` 取 phone-metrics：

- `fresh=false`、没有电池读数或 `collected_at` 不对的不推（worker 收不到新读数，到截止点自己进入 `device_stale`）；
- 推的读数带源端采样时间 `collected_at` 和年龄 `age_s`（phone-metrics 的 `age_seconds` + 转发耗时）。worker 只在采样比上一份新时更新截止点
  （收到时刻 + `stale_s` − `age_s`），同一份采样重复推送不续期；
- 推送失败（worker 没升级回 404、连不上）只记日志，同一种失败原因变了才再记。

| 管理接口（管理令牌） | 用途 |
|---|---|
| `GET /v1/admin/workers` | 每台：`metrics_url`、`push_enabled`、最近一次取数时间和错误、`fresh`、`collected_at`、`age_s`、读数、最近一次推送时间、结果（worker 的回应）和错误 |
| `DELETE /v1/admin/workers/{name}/push` | 暂停推送（读数过期演练用，不动 phone-metrics）：照常取数，不推；worker 到截止点进入 `device_stale` |
| `POST /v1/admin/workers/{name}/push` | 恢复推送。开关只在内存里，重启后恢复为推送 |

## 挂起（M-747）

- 进入：同一任务被 worker 以 `battery_low` / `device_stale` 中止，累计到 `max_power_aborts` 次。记在 `holds` 表，`jobs.state` 仍是 `queued`。
- 对外：`GET /v1/jobs/{id}` 是 `state: "queued"` 加 `hold: {reason, since, stops}`；`error` 里是上次中止的原因。v1 的状态枚举没变，0.1.0.0 插件按排队处理。
- 中止后重新排队（过热、电源、换机重试）不续转，重派时从 0% 开始；重新排队那一刻就把 `progress` 清成空的，排队中不带上次的进度（M-811）。
- 派单跳过挂起的任务；挂起不算 running，不影响 drain 的 `idle` / `drained`（`DrainStatus.held` 只报告）。
- `GET /v1/admin/holds` 列出挂起的任务（id、原因、起始时间、次数、成品名）；`DELETE /v1/admin/holds/{id}` 放回：去掉挂起、中止次数清零、回到正常排序。
  调用方 `DELETE /v1/jobs/{id}` 取消挂起的任务时挂起一起去掉。
- 计次、重排、挂起在同一个事务里，写失败时整体回滚（任务仍是 running，下一轮再看到这次中止只计一次）。

**回退到 `617364b` 的调度服务**：新表（`holds`、`power_aborts` 等）旧代码不读，库可以原样保留，旧版能打开（CI 里用原样拷贝的旧代码测过，
见 `tests/test_scheduler_compat.py`）。但旧版看不到挂起：**挂起的任务会变回普通排队任务、会被派出去**。所以回退时先用 `paused: true` 冻结启动旧版，
回退前用 `GET /v1/admin/holds` 导出清单，再决定保留还是取消。新版也能打开旧版写的库（新表 `CREATE TABLE IF NOT EXISTS`，不用迁移）。
**插件不用跟着回退**：0.2.0.0 插件提交时带 `source.duration_s`，旧版 schema 不认识、回 400（不入库）；插件收到 400 就去掉片长、用同一个 id 再交一次，旧版照常接（`tests/test_scheduler_compat.py` 用旧代码验证了「带片长校验不过、不带就接」，插件端见 `HttpTranscodeServiceTests.SubmitRetriesWithoutDurationOn400`）。反过来，0.2.0.0 之前的插件交过、没收到应答的任务，升级插件后带片长重交同一个 id：新版比较请求时不看 `duration_s`，回 200 取回已有任务，不回 409。新版接单时 `jobs.request` 里**不存**片长（另存 `job_hints` 表，旧版不读），所以新版接了带片长的任务、应答丢了、再带库回退到旧版，插件去掉片长重交，旧版拿库里那份逐字比较也相同，回 200 找回原任务（`test_rollback_after_new_scheduler_took_job_with_duration`）；再升回新版片长还在。

测试：`tests/test_scheduler_contract.py`（契约测试，后面接两台假手机，含 drain 那组）、`tests/test_scheduler.py`（上表每一行）、
`tests/test_scheduler_drain.py`（drain：拒绝新提交且不入库、和提交互斥、不派单、跑着的跑完、失败重排后不派、重启后保持、正在派 / 上传 / 待取消旧任务算不空闲、
派发途中重启后接管且不报空闲、派发结果写库失败后保留记录并接管、重启前留下的派发核对（DELETE 404 fenced 收回授权并封住 id、问不到转待取消）、旧版 worker 只回普通 404 时一直不报空闲（含原提交随后入队、被取消到终态后才放行）、
超时后 404 先返回而原提交后到也入不了队、取消后手机没停下和手机失联都不算空闲、管理令牌）、
`tests/test_scheduler_http.py`（http 存储方式：假手机真的走存储协议读原片和字幕、传回成品；没收到成品不认成功；授权收回；调用方不能指定存储）、
`tests/test_scheduler_unattended.py`（电源 / 读数中止让位、挂起、放回、挂起不影响 drain、排序、事务回滚、空间检查、读数转发端到端和管理接口）、
`tests/test_scheduler_compat.py`（和 `617364b` 互相打开对方的库）。
