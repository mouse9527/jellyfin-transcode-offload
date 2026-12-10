# 转码服务接口 v1

定义在 `openapi.json`（OpenAPI 3.1，JSON，方便只用标准库的实现直接读取并按它校验请求）。示例在 `examples/`。

## 约定
- **四个接口**：`GET /v1/capabilities`、`POST /v1/jobs`、`GET /v1/jobs/{id}`、`DELETE /v1/jobs/{id}`。
- **鉴权**：全部要 `Authorization: Bearer <令牌>`；没有或不对一律 401 `unauthorized`。每个后端用自己的令牌（调用方 → 调度服务一份，调度服务 → 每台手机各一份）。
- **声明式目标规格**：请求只写「要什么」（编码、profile、level、分辨率上限、HDR10/SDR、CBR/VBR 和码率、AAC 声道和码率、字幕方式），**不接受 ffmpeg 参数**；schema 里所有对象都是 `additionalProperties: false`，多一个字段就 400。
- **幂等**：`id` 由调用方生成。同一个 `id` 再提交同样的请求返回 200 和现有任务；请求不同返回 409 `id_conflict`。
- **能力**：目标超出 `capabilities` 声明（例如 level 6.1、码率超上限）返回 422 `unsupported_target`；暂时不能接（忙、过热、和 mobile-mcp 冲突）返回 503，`retryable: true`。
- **路径**：都是被调用方命名空间里的绝对路径。调用方（Jellyfin 插件）发 Jellyfin 看到的路径；调度服务按 ConfigMap 里的映射表换成手机挂载路径，再把结果路径换回来。
- **成品**：写到 `<目录>/<basename>.mp4.part`，校验通过后改名为 `<basename>.mp4`；外挂字幕写成 `<basename>.<语言>.<srt|ass|…>`。`DELETE` 取消并删掉 `.part`，不删已完成的成品。
- **状态**：`queued → running → verifying → succeeded | failed | cancelled`。失败带 `error.code` 和 `retryable`。

## 错误码
| code | HTTP / 场景 | retryable |
|---|---|---|
| `unauthorized` | 401 | 否 |
| `bad_request` | 400：schema 不符、JSON 坏 | 否 |
| `not_found` | 404 | 否 |
| `id_conflict` | 409 | 否 |
| `unsupported_target` | 422 | 否 |
| `busy` / `unhealthy` | 503 | 是 |
| `path_not_mapped` / `path_not_allowed` | 400 / 任务失败：路径不在映射表或允许目录内 | 否 |
| `source_missing` / `unsupported_source` | 任务失败：原片不在、原片规格做不到（例如杜比视界 P5 要 HDR10、SDR 片要 HDR10） | 否 |
| `source_changed` | 任务失败：原片大小和提交时给的 `size_bytes` 不一致（排队期间被替换） | 否 |
| `output_exists` | 任务失败：成品已存在 | 否 |
| `output_busy` | 任务失败：`.part` 正在被别的任务写 | 是 |
| `no_space` | 任务失败：输出目录空间不够 | 是 |
| `ffmpeg_failed` / `verify_failed` | 任务失败：编码失败 / 成品校验不过 | 是 |
| `thermal` / `preempted` | 任务失败：过热、Thermal Status 变化 / 被 mobile-mcp 抢占 | 是 |
| `worker_lost` / `worker_restarted` | 任务失败：失联 / worker 重启 | 是 |
| `cancelled` | 被取消 | 否 |

## 契约测试
`python/contract_suite.py`：任何实现都跑同一套（鉴权、能力 schema、提交/幂等/冲突、拒绝 ffmpeg 参数和不合法请求、超能力 422、404、跑完、取消）。
本 PR 用内存假后端（`python/fake_backend.py`）自检；手机 worker 和调度服务的 PR 各自接上这套。
