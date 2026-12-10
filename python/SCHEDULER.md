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
| 路径映射 | `path_map` 最长前缀：`/media/videostation` ↔ `/mnt/nas/VideoStation`（可按 worker 覆盖）；`..` 跳出映射目录的路径拒绝；映射不了 400 `path_not_mapped` |
| 优先级 | `priority` 大的先派，其次按提交时间 |
| 暂停 / 时间窗 | 配置 `paused: true` 只排队不派；`dispatch_windows: ["00:00-08:00"]` 只在窗口内派（本地时间，容器 `TZ=Asia/Shanghai`） |
| 持久化 | SQLite（`/state/scheduler.sqlite3`，local PV，不放 NAS）；重启后接着跟踪 |
| 取消 | 调用方 `DELETE` → 排队中的直接取消；已派出的同步 `DELETE` worker，连不上就记进「待取消」 |

worker 的派发 id 是 `<任务 id>.d<第几次派发>`，`Job.attempts` 是派发次数，`assigned_to` 是手机名。

令牌：调用方 → 调度服务一份（`TOW_CALLER_TOKEN`），调度服务 → 每台手机各一份（`TOW_WORKER_TOKEN_*`），都从 k8s Secret 以环境变量注入。

测试：`tests/test_scheduler_contract.py`（契约测试，后面接两台假手机）、`tests/test_scheduler.py`（上表每一行）。
