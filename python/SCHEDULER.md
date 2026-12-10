# k8s 调度服务（`tow_scheduler.py`）

接口 v1 的聚合实现：对调用方（Jellyfin 插件）就是一个转码服务，对内把任务派给手机 worker（同一个接口）。只用标准库，
集群里跑 `python:3.13-slim` + ConfigMap（清单在 `mouse9527/k8s` 的 `deployment/media/`），不用自建镜像。

| 行为 | 做法 |
|---|---|
| 并发 | 每台手机 1 个：只派给健康、`accepting`、本服务没有派过活、也没有待取消旧任务的 worker；总并发 = 启用的 worker 数 |
| 健康检查 | 每 `health_s`（60s）`GET /v1/capabilities`；能力声明存库，手机离线时仍按上次的能力判断 422 |
| 选机 | 能做这个目标的空闲 worker 里，优先没在这部片上失败过的；只剩失败过的也派（单台降级）；都离线就排队 |
| 重试 | worker 报可重试失败就重新排队、换机；`ffmpeg_failed` / `verify_failed` 等计次数（`max_attempts`=3），`thermal`、`preempted`、`worker_lost`、`worker_restarted`、`busy`、`output_busy`、`no_space` 不计；不可重试的直接失败 |
| 失联 | 跑着的任务 `lost_after_s`（15 分钟）查不到就重新排队，旧任务记进「待取消」，worker 回来后先 `DELETE` 掉再派新活 |
| 存储方式 | 按 worker 配置 `storage`：`path`（worker 自己挂 NAS，走下一行的路径映射）或 `http`（worker 不挂 NAS，见下面「http 存储方式」）。worker 能力里没有对应的 `storage.source` 就判不健康（`storage_mismatch:<方式>`）。调用方只能用 `source.path` / `output.directory`，传 `uri` / `upload` 回 422 |
| 设备状态 | worker 能力里的 `device`（电池 / CPU 温度、电量、充电、温控档位）和 `ffmpeg_version` 原样转进 `capabilities.workers[]`，插件队列页显示 |
| 路径映射 | `path_map` 最长前缀：`/media/videostation` ↔ `/mnt/nas/VideoStation`（可按 worker 覆盖）；`..` 跳出映射目录的路径拒绝；映射不了 400 `path_not_mapped` |
| 优先级 | `priority` 大的先派，其次按提交时间 |
| 暂停 / 时间窗 | 配置 `paused: true` 只排队不派（改了要重启，也不挡提交）；`dispatch_windows: ["00:00-08:00"]` 只在窗口内派（本地时间，容器 `TZ=Asia/Shanghai`） |
| drain（暂停接单） | 管理接口运行中切换：不接新提交（503 `draining`）、不派单、跑着的照常跑完；存库，重启后保持；报是否空闲。见下面「drain」 |
| 持久化 | SQLite（`/state/scheduler.sqlite3`，local PV，不放 NAS）；重启后接着跟踪 |
| 取消 | 调用方 `DELETE` → 排队中的直接取消；已派出的同步 `DELETE` worker，连不上就记进「待取消」 |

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
| `GET /v1/admin/drain` | 状态：`draining`、`since`、`reason`、`idle`、`drained`、`running`、`dispatching`、`uploads_in_progress`、`queued`、`orphans`、`blocking_orphans`、`active_jobs` |
| `DELETE /v1/admin/drain` | 关闭，恢复接单和派单（排队中的任务接着派） |

- 打开期间：新提交回 503 `draining`（`retryable: true`，`Retry-After: 600`，可用 `drain_retry_after_s` 改）；插件把它当「稍后用同一个 id 重交」，不算失败。
  同一个 id、同样请求的重交（插件取回已有任务）照常 200。查询、取消照常。
- 不派单：排队中的不派；跑着的任务失败后重新排队的也不派；跑着的任务照常跟踪、跑完、写回 NAS。
- 空闲 `idle` = 没有已派出没结束的任务（running / verifying）、没有正在派的（已决定派、手机还没回应）、文件端口上没有正在写 NAS 的上传、
  没有直挂 NAS（`storage: path`）的手机上待取消的旧任务。http 方式手机上待取消的旧任务不算：它的授权已经失效，读不了原片也写不进 NAS。
  `drained` = 打开且空闲。
- 持久化：存在 SQLite 的 `settings` 表，重启后仍是打开的（日志会打一行「drain 仍然打开」）；只有 `DELETE` 才关。

### 片库整理脚本（M-724）怎么用

调度服务只在集群内（`transcode-offload.media.svc:8080`，NetworkPolicy 只放 Jellyfin）。脚本在 master 上跑，经 port-forward 访问；
管理令牌放在 Secret `media/transcode-offload-tokens` 的 `admin-token`（部署时新加这个 key，并在 Deployment 里注入成 `TOW_ADMIN_TOKEN`，
Jellyfin 那边不挂），脚本现读现用，不落盘、不进日志：

```sh
TOW=http://127.0.0.1:18080                 # kubectl --context mouse -n media port-forward deploy/transcode-offload 18080:8080
AUTH="Authorization: Bearer $(kubectl --context mouse -n media get secret transcode-offload-tokens -o jsonpath='{.data.admin-token}' | base64 -d)"

# 1. 打开 drain（幂等）。返回 200 且 draining=true 才继续；404 = 线上版本没有管理接口或没配管理令牌 → 停下，什么都不动
curl -fsS -X POST -H "$AUTH" -H 'Content-Type: application/json' -d '{"reason":"M-724 批 D"}' "$TOW/v1/admin/drain"

# 2. 轮询到空闲：drained=true（running=0、dispatching=0、uploads_in_progress=0、blocking_orphans=0）
#    有任务在跑时要等它转完（4K 一部一个多小时）；超时（例如 3 小时）就停下，不缩容，drain 保持打开，由人决定
curl -fsS -H "$AUTH" "$TOW/v1/admin/drain"   # 看 .drained

# 3. 缩容调度服务（和 downloader 一样按现有 wp_* 流程，留底副本数）→ 做 NAS 整理 → 拉起，等 READY
# 4. 拉起后再查一次：draining 仍是 true（持久化），drained=true
# 5. 关闭 drain，恢复接单
curl -fsS -X DELETE -H "$AUTH" "$TOW/v1/admin/drain"
```

失败时：
- 第 1 步失败（连不上、401/403/404）：不缩容，什么都不动，报错退出。
- 第 2 步超时：不缩容；drain **保持打开**（插件那边只是等重试，不算失败），报出 `active_jobs` 交给人决定：等它跑完，或在插件页取消那部片后重跑脚本。
  如果决定放弃这次整理，执行第 5 步关闭 drain。
- 第 3 步失败或中途中断：drain 保持打开，调度服务即使被别人拉起也不会接单或派单；按脚本的状态文件重跑 `release` / `rollback` 恢复，
  恢复完（调度服务 READY）再执行第 5 步。**只要第 5 步没执行，就一直不接单**——这是故意的，宁可多等，不在整理中途开始写 NAS。
- 第 5 步失败：调度服务一直不接单（插件每 10 分钟重交一次，不算失败），重跑第 5 步即可。脚本退出码非零，提醒人处理。

drain 挡不住的：直接 `kubectl exec` 进调度服务改库、或手动往 NAS 写文件。手机上的 worker 自己不知道 drain（drain 只在调度服务），
但手机只能经调度服务的一次性授权读写 NAS，空闲时没有有效授权。

测试：`tests/test_scheduler_contract.py`（契约测试，后面接两台假手机，含 drain 那组）、`tests/test_scheduler.py`（上表每一行）、
`tests/test_scheduler_drain.py`（drain：拒绝新提交且不入库、和提交互斥、不派单、跑着的跑完、失败重排后不派、重启后保持、正在派 / 上传 / 待取消旧任务算不空闲、管理令牌）、
`tests/test_scheduler_http.py`（http 存储方式：假手机真的走存储协议读原片和字幕、传回成品；没收到成品不认成功；授权收回；调用方不能指定存储）。
