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
| 暂停 / 时间窗 | 配置 `paused: true` 只排队不派；`dispatch_windows: ["00:00-08:00"]` 只在窗口内派（本地时间，容器 `TZ=Asia/Shanghai`） |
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

令牌：调用方 → 调度服务一份（`TOW_CALLER_TOKEN`），调度服务 → 每台手机各一份（`TOW_WORKER_TOKEN_*`），都从 k8s Secret 以环境变量注入。

测试：`tests/test_scheduler_contract.py`（契约测试，后面接两台假手机）、`tests/test_scheduler.py`（上表每一行）、
`tests/test_scheduler_http.py`（http 存储方式：假手机真的走存储协议读原片和字幕、传回成品；没收到成品不认成功；授权收回；调用方不能指定存储）。
