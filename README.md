# jellyfin-transcode-offload

自动离线转码（Part of mouse9527/k8s#608）：Jellyfin 插件按规则找出电视 / Chrome 不能直接播放的片子，
提交给一个与实现无关的**转码服务接口 v1**；我们的实现是 k8s 里的调度服务 + 两台小米 14 上的 worker。
成品写回原片同目录（`<原片名> - <规格标签>.mp4`），插件校验后在 Jellyfin 里挂成同一条目的版本。

| 目录 | 内容 |
|---|---|
| `api/` | 接口 v1（OpenAPI 3.1，JSON） |
| `python/` | 共用 HTTP 层、契约测试、手机 worker、k8s 调度服务（都只用 Python 标准库） |
| `plugin/` | Jellyfin 插件（.NET，对应 Jellyfin 12.4） |

本仓库只放代码；集群清单在 `mouse9527/k8s` 的 `deployment/media/`。编译和测试只在 GitHub Actions 里跑。
