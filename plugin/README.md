# Jellyfin 插件：Transcode Offload（Jellyfin 12.4）

按规则找出电视 / Chrome 不能直接播放的片子，交给转码服务（[接口 v1](../api/README.md)）离线转码，
成品用 Jellyfin 自带的 ffprobe 独立校验后，**在 Jellyfin 进程内**挂成原片同一条目的版本，默认播放成品。

插件只依赖接口 v1（多态）：我们的实现是 k8s 调度服务 + 小米 14（`python/tow_scheduler.py`、`python/tow_worker.py`），
换成别的实现插件不用改。

## 流程

```
扫描（计划任务，每 6 小时 + 每次扫库后）
  └─ 每个电影 / 剧集：规则判定（和 M-721 rules.json 同一套）
       ├─ 没流信息 / 光盘镜像 / 杜比视界 P5 / HLG → 标出来给人看，不转
       ├─ 不是「必须转」档（默认只转 must）→ 跳过
       ├─ 同条目已有能直接播的版本或我们的成品 → 跳过
       ├─ 同名成品已在磁盘上 → 直接进入校验
       └─ 定规格（2160p HEVC HDR10 等）→ POST /v1/jobs（新片优先级高）
跟踪（后台每分钟）
  Submitted ──GET──▶ 服务端成功 ──▶ Verifying（Jellyfin ffprobe 校验 codec/profile/level/分辨率/HDR10/音轨/时长）
      │                                   └─ 通过 ──▶ AwaitingLink ──▶ 成品进库后挂版本 ──▶ Done
      └─ 失败：可重试且没到次数 ──▶ RetryWait（1 小时后用新 id 再交）；否则 Failed
对账（每天 04:00）：Done 的条目版本链接丢了就重新挂
```

- 所有操作串行（一把锁），版本链接同一时间只做一个（参照 Pre-Transcode 的 `AlternateVersionMerger`）。
- Jellyfin 已按文件名自己把成品归进原片条目（`<文件夹名> - <标签>.mp4` 命名）时，**不再加链接**，
  这时默认版本由 Jellyfin 的排序决定（台账里 `LinkMode = jellyfin`）。
- 成品没有被 Jellyfin 归组时，用和 12.4 `/Videos/MergeVersions` 一样的数据库链接把成品设为主版本
  （`GetMediaSources` 把条目自己的文件排第一，所以主版本 = 默认播放）；原片的 TMDB 等 id 复制给成品，并排一次元数据刷新。
- NFS 上没有文件变化通知：成品转好 10 分钟后还没进库，最多每 `ScanCooldownMinutes` 分钟触发一次媒体库扫描。
- 台账存在插件数据目录的 `ledger.json`（重启不丢）。

## 安装（临时 Jellyfin 实例先验证，见 Owner 决定）

1. GitHub Actions `plugin` 工作流的产物 `transcode-offload-<版本>.zip`，解压到 Jellyfin 的
   `/config/plugins/`（得到 `/config/plugins/TranscodeOffload/{Jellyfin.Plugin.TranscodeOffload.dll,meta.json}`），重启 Jellyfin。
2. 令牌**不放插件配置**（配置文件在共享存储上）：k8s 里把 Secret `transcode-offload-tokens` 的 `caller-token`
   挂到 `/run/secrets/transcode-offload/caller-token`，或注入环境变量 `TRANSCODE_OFFLOAD_TOKEN`。
3. 控制台 → 插件 → Transcode Offload：填转码服务地址，点「测试转码服务连接」，确认后再勾「启用」。
   **默认是关的**：装上不会提交任何任务。
4. 左侧菜单「离线转码」看队列：进行中（进度、速度、剩余时间、哪台手机，传回进度，温控降速 / 暂停和累计暂停时间）、失败 / 取消（可重试）、
   需要人工看的片子、已完成；顶部一行是转码服务和每台手机的状态（电池 / CPU 温度、电量、是否充电、温控档位）。

插件只提交 `source.path` / `output.directory`（调用方路径），不关心手机怎么读写：手机挂不了 NAS 时由调度服务提供 HTTP 源、
接收传回的成品并写进原片目录（接口 v1 的存储方式，见 `api/README.md`），插件看到的成品路径不变。

## 配置

| 字段 | 默认 | 说明 |
|---|---|---|
| `Enabled` | `false` | 总开关 |
| `ServiceUrl` | `http://transcode-offload.media.svc:8080` | 转码服务地址（`.svc` 在 Jellyfin 的 NO_PROXY 里） |
| `TokenEnvVar` / `TokenFile` | `TRANSCODE_OFFLOAD_TOKEN` / `/run/secrets/transcode-offload/caller-token` | 令牌来源，先环境变量后文件 |
| `PreferOutputAsDefault` | `true` | 挂版本时成品当主版本 |
| `MaxSubmitPerRun` | 20 | 每次扫描最多新提交几部 |
| `MaxAttempts` | 2 | 插件层面最多提交几次（调度服务自己还会换手机重试） |
| `ScanCooldownMinutes` | 60 | 等索引时触发扫库的最短间隔，0 = 不触发 |
| `RulesJson` | 空 | 判定口径 / 成品规格，只写要改的字段，见 `Core/RuleSet.cs` |

## 开发

本机不编译不跑测试（Owner 2026-11-19），全部在 GitHub Actions：

- `Jellyfin.Plugin.TranscodeOffload.Tests`：规则判定、规格和文件名、台账状态机、成品校验、版本链接决策、台账持久化、HTTP 客户端。
- `FakeBackendContractTests`：CI 先起 `python/fake_backend.py`（按 `api/openapi.json` 校验请求），
  插件的 HTTP 客户端和状态机对它跑一遍提交 / 幂等 / 冲突 / 422 / 401 / 取消 / 跑完。

## 已知限制

- 成品当主版本后，原片条目上的观看记录 / 进度不迁移到成品条目（库里约 20 条观看记录）。
- 条目在 Jellyfin 里已经属于别的版本组时不自动链接，标为 `link_conflict` 给人看。
- 文本字幕由转码服务写成外挂字幕；图形字幕（PGS 等）手机端不做 OCR，记在任务备注里。
