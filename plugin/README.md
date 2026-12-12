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
  提交被拒 503 draining（转码服务暂停接单，例如片库整理）──▶ RetryWait（10 分钟后用同一个 id 再交）：
      不算失败（不记错误码、不加次数、不打警告），队列页显示「转码服务暂停接单」；同一轮扫描 / 跟踪里不再发提交请求
对账（每天 04:00）：Done 的条目版本链接丢了就重新挂
```

- 所有操作串行（一把锁），版本链接同一时间只做一个（参照 Pre-Transcode 的 `AlternateVersionMerger`）。
- Jellyfin 已按文件名自己把成品归进原片条目（`<文件夹名> - <标签>.mp4` 命名）时，**不再加链接**（按文件名归的组每次扫库都会重建，
  插件改它的主版本也留不住），但要**确认默认播放的是成品**：12.4 按文件名归组时，文件名和文件夹名完全相同的文件当主版本
  （`VideoListResolver`），否则带分辨率字样（`[0-9]{3,}[ip]`）的文件按分辨率从高到低排在前面，再按文件名排。
  12.4 没有给插件改这个顺序的接口（`IMediaSourceProvider` 只能追加动态源；默认播放 = 主版本自己的文件）。
  默认播的不是成品时（原片文件名和文件夹名完全相同而当主版本；或不同名，但原片名分辨率比成品高、同分辨率时文件名排在成品前面），
  按 Owner 2026-12-10 的决定（同名、不同名两类都）**接受默认播原片**：条目算完成（台账 `LinkMode = jellyfin`），留标记
  `default_is_source`，列进插件页「需要人工看的片子」，看的时候由用户在版本里手动选成品；不改原片文件名、不改成品命名，插件也不写 NAS。
  每天的对账复查默认播放：变成成品了就清掉标记，又不是成品了就补上标记，状态都保持完成。
  开着「播放时自动选版本」（总开关加任一子开关，见下文）时，按开关口径 `default_is_source` 只记在完成单上、不进「需要人工看的片子」；
  完成单说明写明能不能自动换成品取决于客户端和开着哪个子开关（例如只开服务端重排时，网页播放带 `MediaSourceId`，不会自动换），
  没自动换、原片又放不了时仍要在版本里手动选成品。已有的这类标记在下一轮跟踪（或每天对账）时清掉，只清这个原因，
  同一路径别的原因的标记不动；开关关掉后按原来的口径重新列回去（M-811）。
- 「是否已同组」（跟踪判完成、每天对账判链接还在，同一个口径）：按路径找原片和成品时**连备用版本一起找**，再看原片所在组的
  **主版本**的 `GetAllVersions()` 里有没有成品，原片、成品谁当主版本都算挂好（M-832）。12.4 的 `FindByPath` 会滤掉备用版本
  （`PrimaryVersionId` 指向同库主版本的，以及按文件名归组时带 `OwnerId` 的），原片被降成备用版本（插件按 `PreferOutputAsDefault`
  挂的，或 Jellyfin 按文件名排序让成品当主版本）后就「找不到原片」，以前会一直判等扫库、每小时触发一次扫库，对账还会把完成单退回
  AwaitingLink；现在改用 `GetItemList` + `IncludeOwnedItems = true`（只设 `IncludeAlternateVersions` 还是会被 `OwnerId` 那条滤掉）。
- 成品没有被 Jellyfin 归组时，用和 12.4 `/Videos/MergeVersions` 一样的数据库链接把成品设为主版本
  （`GetMediaSources` 把条目自己的文件排第一，所以主版本 = 默认播放）；原片的 TMDB 等 id 复制给成品，并排一次元数据刷新。
- NFS 上没有文件变化通知：成品转好 10 分钟后还没进库，最多每 `ScanCooldownMinutes` 分钟触发一次媒体库扫描。
- 台账存在插件数据目录的 `ledger.json`（重启不丢）。插件自己做的每条链接都先在台账里记**链接日志**（两边原来的版本链接、
  做到哪一步），每做完一步落一次盘；写入顺序是「主版本先列出备用版本 → 转移备用版本原来的链接 → 备用版本指向主版本 → 改播放列表 / 合集引用」，
  任何一步中断都不会把条目藏掉。中断的链接下一轮先按日志撤回原样再重做。
- 播放列表 / 合集里对被藏版本的引用：**先记日志再改**。逐个父条目把改前、改后的完整子项序列（`Before` / `After`）、引用位置和改法
  （父条目里原来没有主版本 → 改指向主版本；已经有 → 删掉重复的那条，和 Jellyfin 自己合并版本一样）记进日志落盘，再改，改完再记一次。
  12.4 的播放列表 / 合集条目没有单条 id（表主键是父条目 + 位置），只看 id 序列分不出「用户删掉插件写的那条、又手动加回同一个成品」，
  所以插件保存父条目后还记下它的修订时间（`AfterSavedUtc` = 保存后的 `DateLastSaved`；用户每次增删都会保存父条目、刷新这个时间）。
  撤销时**只还原日志里记下的父条目**，而且只在现状和 `After` 逐项一致、**且修订时间没变**（没人再保存过这个列表）时把记下的位置改回 / 补回；
  现状已经是 `Before` 就不写；其他情况（链接后用户在这个列表里删过、加过、换过顺序，或删了又加回同一个成品，或保存后没来得及记下修订时间）
  就**保留现状、不猜**，核对报 `needs_manual_check`，
  按 B 里的办法人工处理。成品上别的引用一律不动。

## 安装（临时 Jellyfin 实例先验证，见 Owner 决定）

1. GitHub Actions `plugin` 工作流的产物 `transcode-offload-<版本>.zip`，解压到 Jellyfin 的
   `/config/plugins/`（得到 `/config/plugins/TranscodeOffload/{Jellyfin.Plugin.TranscodeOffload.dll,meta.json}`），重启 Jellyfin。
2. 令牌**不放插件配置**（配置文件在共享存储上）：k8s 里把 Secret `transcode-offload-tokens` 的 `caller-token`
   挂到 `/run/secrets/transcode-offload/caller-token`，或注入环境变量 `TRANSCODE_OFFLOAD_TOKEN`。
3. 控制台 → 插件 → Transcode Offload：填转码服务地址，点「测试转码服务连接」，确认后再勾「启用」。
   **默认是关的**：装上不会提交任何任务。
4. 左侧菜单「离线转码」看队列：进行中（进度、速度、剩余时间、哪台手机，传回进度，温控降速 / 暂停和累计暂停时间；
   调度服务挂起的任务显示「已挂起」和原因、已中止次数、起始时间，被中止后重新排队的显示「上次中止：原因，将从头重转」，
   不显示上次中止那一刻的进度——不续转，重派从 0% 开始）、失败 / 取消（可重试）、
   需要人工看的片子、已完成；顶部是转码服务状态和每台手机一行（在线与最后上报时间、电量、电池温度、是否插电及类型、不接单的原因
   如 `battery_low:55%` / `unplugged` / `device_stale`；手机没报设备状态时显示「没有设备状态」）。

## 管理员接口

都在 `/TranscodeOffload` 下，只给管理员（`RequiresElevation`）。

| 接口 | 说明 |
|---|---|
| `GET Jobs` | 台账（队列页用） |
| `GET Service` | 转码服务 `GET /v1/capabilities` 原样转发（含每台手机 `workers[]`）；连不上 502 |
| `POST Sweep` | 后台扫一遍全库（202） |
| `POST Items/{itemId}/Submit` | 立即按规则评估并提交指定的一部片（0.2.0.0）：和扫描同一套判断和台账流程，**不受 `MaxSubmitPerRun` 限制**。200 返回台账行（已提交；同名成品已在时为校验中）；404 没有这个条目；409 `disabled`（插件总开关关着）或 `already_in_ledger`（台账里已有，失败 / 取消的用重试）；422 按规则不转（`code` 为原因：`not_needed`、`source_too_new`、`has_playable_version`、`no_stream_info`、`unsupported_container`、`is_output`、`unsupported_item_type`…） |
| `POST Jobs/{key}/Retry` | 重试失败 / 取消的条目：204；404 没有或不是失败 / 取消；409 `disabled`（0.2.0.0） |
| `POST Jobs/{key}/Cancel` | 取消：204；404；转码服务没收到取消 502 |
| `GET Links` / `POST Links/UnlinkAll` | 版本链接核对 / 撤销全部并关闭插件，见下一节 |

「立即提交」和「重试」先拿插件的锁，**拿到锁之后**才看总开关：「撤销全部链接并关闭插件」先关开关再等锁，
已经在等锁的提交 / 重试拿到锁后也回 409，不往转码服务交任务、不改台账。

插件只提交 `source.path` / `output.directory`（调用方路径），不关心手机怎么读写：手机挂不了 NAS 时由调度服务提供 HTTP 源、
接收传回的成品并写进原片目录（接口 v1 的存储方式，见 `api/README.md`），插件看到的成品路径不变。

## 停用 / 卸载与恢复

插件会改 Jellyfin 数据库（成品当主版本：原片挂到成品下、播放列表 / 合集里对原片的引用改到成品、原片的 TMDB 等 id 复制给成品）。
停用或卸载插件**不会**自动撤回这些改动，按下面做。成品文件一律不删（删不删由 Owner 定，路径在台账 `OutputPath`）。

先分清台账里每条的状态（页面「版本链接」一节点「核对链接」，或 `GET /TranscodeOffload/Links`，要管理员令牌）：

| 核对状态 | 含义 |
|---|---|
| `linked` | 链接做完，现状和日志一致 |
| `interrupted` | 链接做了一半（日志里的 `Step`：`started` / `primary_saved` / `moved` / `alternate_saved` / `refs_planned` / `rerouted`） |
| `restored` | 已撤回原样 |
| `mismatch` / `missing` | 现状和日志对不上 / 条目不在了（附具体问题；也核对日志里记下的每个播放列表 / 合集的引用） |
| `needs_manual_check` | 日志里记下的播放列表 / 合集在链接后被人改动过（或不在了），插件确认不了哪条引用是它改的，没有自动还原 |
| `jellyfin_grouping` | Jellyfin 按文件名归的组，插件没改数据库，不用撤 |

### A. 插件还在（推荐：停用、卸载之前做）

1. **留底**：`GET /TranscodeOffload/Links` 的输出存一份（每条的主版本 / 备用版本 id 和路径，卸载后手工恢复要用）。
2. 页面点「撤销全部链接并关闭插件」（`POST /TranscodeOffload/Links/UnlinkAll`）：先关插件总开关（不再提交、不再链接），
   再对每条 `linked` 和 `interrupted` 按日志撤回：两边的 `PrimaryVersionId`、版本列表恢复到链接前；日志 `Refs` 里记下的播放列表 / 合集
   （本次链接改过或准备改的）逐个还原：现状和日志 `After` 一致且修订时间没变才把记下的位置改回原片 / 在原位置补回原片，被人动过的保留现状、
   报 `needs_manual_check`；没记的父条目、成品上别的引用不动。
   台账里这些条目记为已取消（`unlinked`）。
3. **复验**：返回结果（或再点「核对链接」）每条都是 `restored`（`jellyfin_grouping` 除外）。有 `mismatch` / `interrupted` 就再点一次
   （撤销是幂等的，每步都直接写回原来的值）；还不行按 B 手工处理那几条。`needs_manual_check` 再点也不会变：对照留底里该父条目的
   `Before`（改前的子项序列）在 Jellyfin 里手工把原片加回 / 换回，只改插件改过的那几条。
4. 控制台 → 插件：停用或卸载 Transcode Offload，重启 Jellyfin。
5. **卸载后复验**：库里原片、成品各自单独出现；`GET /Items?ids=<原片 id>,<成品 id>&fields=MediaSourceCount` 两条的
   `MediaSourceCount` 都是 1（或没有这个字段）；A.1 留底里 `Refs` 列出的播放列表 / 合集里是原片。

### B. 插件已经不在了（没来得及做 A），或 A 里个别条目撤不回

用 Jellyfin 自带的「分开版本」：打开**主版本**条目（成品当主版本时库里显示的就是成品）→「…」→「分开版本」，
等价于 `DELETE /Videos/<主版本 id>/AlternateSources`（主版本 id 取自 A.1 的留底或 `ledger.json` 里的 `Link.PrimaryId`）。
它把主版本列出的所有链接版本恢复成独立条目、清空主版本的版本列表。

- 对**做完的链接**和**做了一半的链接**都适用：写入顺序保证从 `primary_saved` 起主版本已经列出了备用版本，「分开版本」能找到它；
  `started` 时还没改任何东西，不用处理。
- 分开后**手工补两件事**：① 播放列表 / 合集里被改过的引用不会自动改回 —— 只处理日志 `Refs` 里列出的父条目（`ParentName` /
  `ParentId`）：`Kind = moved` 的把成品换回原片，`Kind = dropped` 的把原片加回（原位置见 `Indexes`）；`Refs` 为空就没有这件事，
  别的播放列表不要动；② 备用版本原来自己带着的链接（日志 `AlternatePrevLinks`，一般为空）会变成独立条目，需要时在 Jellyfin 里重新「合并版本」。
- 复验同 A.5。

### C. 中途失败但插件照常运行

不用人工处理：后台跟踪发现日志是 `interrupted` 就先按日志撤回原样、再重新判断和链接（台账备注「上次版本链接中断…已撤回原样后重做」），
核对结果回到 `linked`。

## 配置

| 字段 | 默认 | 说明 |
|---|---|---|
| `Enabled` | `false` | 总开关 |
| `ServiceUrl` | `http://transcode-offload.media.svc:8080` | 转码服务地址（`.svc` 在 Jellyfin 的 NO_PROXY 里） |
| `TokenEnvVar` / `TokenFile` | `TRANSCODE_OFFLOAD_TOKEN` / `/run/secrets/transcode-offload/caller-token` | 令牌来源，先环境变量后文件 |
| `PreferOutputAsDefault` | `true` | 挂版本时成品当主版本 |
| `PreferDirectPlayVersion` | `false` | 播放时按客户端能力选版本的总开关（见下一节），和 `Enabled` 独立 |
| `PreferDirectPlayServerReorder` | `false` | 子开关：服务端重排，管 Android TV 等不带 `MediaSourceId` 的客户端 |
| `PreferDirectPlayWebScript` | `false` | 子开关：网页注入脚本，需要 File Transformation |
| `DefaultRenderPgsWebScript` | `true` | 网页默认打开「实验性 PGS 和 VobSub 字幕渲染」（见下文），独立开关，需要 File Transformation |
| `MaxSubmitPerRun` | 20 | 每次扫描最多新提交几部 |
| `MaxAttempts` | 2 | 插件层面最多提交几次（调度服务自己还会换手机重试） |
| `ScanCooldownMinutes` | 60 | 等索引时触发扫库的最短间隔，0 = 不触发 |
| `RulesJson` | 空 | 判定口径 / 成品规格，只写要改的字段，见 `Core/RuleSet.cs` |

## 播放时按客户端能力选版本（0.3.0.0，M-776）

目标：一部片有多个版本时，点播放自动用这台设备能直接播放的版本（都能直放时原片优先；都不能直放时不动）。
总开关 `PreferDirectPlayVersion` + 两个子开关，**默认都关**，总开关和对应子开关都开才生效，两条路径互不依赖、各自失效各自退回现状。

| 客户端 | 子开关 | 做法 |
|---|---|---|
| Android TV 等**播放时不带 `MediaSourceId`** 的客户端 | `PreferDirectPlayServerReorder` | 服务端重排 `POST /Items/{id}/PlaybackInfo` 的版本顺序（`Integration/PlaybackInfoFilter.cs`） |
| 网页（jellyfin-web 12.4） | `PreferDirectPlayWebScript` | 经 File Transformation 注入脚本，详情页改版本下拉框默认值（`Web/directplay.js`） |

### 电视等客户端：服务端重排

Jellyfin 12.4 的 `POST /Items/{itemId}/PlaybackInfo` 先按客户端上报的 DeviceProfile 算出每个版本能不能直放，
再 `SortMediaSources`：**被点的那个条目自己的版本永远排第一**（`MediaInfoHelper.cs:367-418`）。Android TV
（`jellyfin-androidtv` `JellyfinMediaStreamResolver.kt`）不带 `MediaSourceId`、取返回列表里第一个版本，所以把能直放的排到第一就会播它。
插件注册的全局 MVC 动作过滤器只拦这个接口，在 Jellyfin 排完序之后调整（规则在 `Core/DirectPlayOrder.cs`）：

| 情况 | 结果 |
|---|---|
| 排第一的版本能直放 | 不动 |
| 都不能直放 | 不动 |
| 第一个不能直放，后面有能直放的 | 能直放的排前面，**原片优先于成品**（成品按命名规则 `<名> - <分辨率>p HEVC <HDR10\|SDR>` 识别），其余保持原顺序 |

不生效的情况：请求带了 `MediaSourceId`（用户手选，Jellyfin 也只回这一个版本）；请求体没带 DeviceProfile；`AutoOpenLiveStream`；
返回有错误码。过滤器自己出错只记日志，原样返回 Jellyfin 的结果。每次调整记一条 Information 日志「按客户端能力选版本：…」。

**对网页不起作用**：jellyfin-web 12.4 详情页的播放按钮总带下拉框选中的 `mediaSourceId`（`itemDetails/index.js:1963-1970`），
而且 `getOptimalMediaSource` 只要被点条目自己的版本能直放 / 直流 / 转码就选它（`playbackmanager.js:508-543`）。网页靠下一节的脚本。

### 网页：注入脚本改详情页默认版本

- 依赖 **File Transformation** 插件（`IAmParadox27/jellyfin-plugin-file-transformation`，12.4 用发布件 `Release-12.4.0.zip`）。
  本插件启动时检测它：装了就按它 README 的反射接口注册一条 `index.html` 改写（`Integration/WebScriptInjector.cs`），
  没装就什么都不做；配置页显示检测 / 注册结果。改写回调每次请求都看开关，关着原样返回，开关切换不用重启。
- 注入的是 `<script defer src="../TranscodeOffload/web/directplay.js">`，脚本由本插件的接口提供（不要求登录，脚本里没有配置和凭据）。
- 脚本逻辑：详情页（`#/details?id=…`）的版本下拉框 `.selectSource` 有多个版本时：
  1. 逐条照 jellyfin-web 12.4 `browserDeviceProfile.js` 的通用浏览器分支探测，**只用 `<video>.canPlayType`、同样的样本串**
     （Web 播放时就是这么判的；`MediaSource.isTypeSupported` 不参与，免得它说能而 Web 播放档案说不能）：
     H.264（`avc1.42E01E, mp4a.40.2`）profile / level（42 / 51 / 52）、HEVC Main / Main 10 和 level（120 / 123 / 153 / 183 / 186）、
     AV1（8 bit 和 10 bit 都通过才算支持）和 level、VP8 / VP9；动态范围只报 SDR，HDR10 要能解 10 bit 且支持 HDR10；
     从不报杜比视界 / HLG / H.264 High 10；
  2. 带着和 Web 同名同值的条件（`VideoProfile`、`VideoLevel`、`VideoRangeType`、`IsInterlaced`）的精简 DeviceProfile，
     用页面的 `ApiClient` 调一次 `POST /Items/{id}/PlaybackInfo`，由 Jellyfin 判定 `SupportsDirectPlay`；
  3. 浏览器这边再核一遍候选版本的视频流：编码、profile、level、动态范围、**位深**（H.264 / VP8 / VP9 8 bit；HEVC 有 Main 10 才到 10 bit；
     AV1 10 bit）都要**有值且在上限内**，也不能是隔行或非方形像素（Jellyfin 对缺值的条件放行，这里缺值就当确认不了）；
  4. **只有**当前默认版本 `SupportsDirectPlay=false`、另一个版本被判能直放且第 3 步核得过时，才准备改（原片优先于成品）；
  5. 改之前先问一次插件开关 `GET /TranscodeOffload/web/status`（不用登录，只回 `{"Enabled": true|false}`，不缓存；出错当关），
     关着就不改——所以**关掉开关后，已经打开的网页标签页也立即停手**，不用刷新；
  6. 改下拉框并派发一次 `change`（页面据此刷新音轨 / 字幕 / 续播按钮）。
  用户手动改过下拉框（`isTrusted` 的 `change`）就不再动；重新进入详情页时再按规则跑一次。全程 `try/catch`，出错什么也不做。
- 宁可少报：少报最坏是不换版本（退回现状），不会换到这个浏览器放不了的版本。
- 回滚：关网页子开关或总开关即可（新打开的页面不再注入脚本；已打开的页面在下一次改选前查到开关已关就不改）。
  想让已打开页面连脚本本身也卸掉，刷新页面即可，不是必须步骤。

和「默认播放成品」的关系：默认播放成品时被点的就是成品，成品能直放就不动；Jellyfin 按文件名归组、原片当主版本（`default_is_source`）
的片子，原片能直放时不动，放不了而成品能放时才改用成品。

**已验证 / 未验证**：CI 的 `e2e-playbackinfo` 用真 Jellyfin 12.4 容器验证了服务端重排（API 层面）；装 File Transformation 12.4 时
验证了检测、注册、`index.html` 按开关注入 / 不注入、脚本可取；不装时验证了不注册。脚本的判断逻辑有 Node 单测（`web-tests/`）。
**没验证**（开启前在临时实例上验）：浏览器里脚本实际改下拉框和起播的版本；Android TV 实际起播的版本；
换版本后续播位置（12.4 里每个版本是独立条目，进度各记各的）。

## 网页默认打开 PGS 字幕渲染（0.3.1.0，M-815）

目标：网页放带 PGS 图形字幕的片子、打开字幕时，由浏览器自己画字幕，不要求服务端烧字幕（视频转码关着时烧字幕会直接失败）。

- jellyfin-web 12.4 的「设置 → 字幕 → 实验性 PGS 和 VobSub 字幕渲染」只存在**浏览器的 localStorage** 里
  （`appSettings`，键 `subtitlerenderpgs`，不带用户 Id，不同步到服务端；`subtitlesettings.js:80,110`、`appSettings.js:263-274`），
  所以改服务端的用户显示偏好没用。播放前生成设备能力表时读它，值为 `"true"` 才声明能自己画 `pgssub`
  （和 `.mks` 里的 `vobsub`）（`browserDeviceProfile.js:1613-1643`）。
- 做法：开关 `DefaultRenderPgsWebScript`（**默认开**，和 `Enabled`、选版本开关都独立）开着时，经 File Transformation 往 `index.html`
  的 `<head>` 最前面加 `<script defer src="../TranscodeOffload/web/pgsdefault.js">`（`Web/pgsdefault.js`）。
  defer 脚本按文档顺序执行，它排在 jellyfin-web 自己的脚本之前，所以第一次播放前一定已经写好。
- 脚本逻辑：这个浏览器没有标记 `tow-pgs-default-v1` 时，把 `subtitlerenderpgs` 写成 `"true"`，再写标记；有标记就什么都不做。
  **只写一次**：用户以后自己关掉不会被改回；清掉浏览器数据（标记一起没了）后会再写一次。设置写成了、标记没写成（配额将满）时把设置恢复成原值（原来没有就删掉），
  不会留下「改成开、却没标记」的状态。localStorage 不可用时什么也不做，不影响页面。
- 脚本接口 `GET /TranscodeOffload/web/pgsdefault.js` 不要求登录、不缓存；开关关着时只回一段空注释，
  所以浏览器拿着开关关掉之前的 `index.html` 也不会再写。
- 不管 DVD 字幕：MKV 里的 `dvd_subtitle` 网页照样要求烧字幕（jellyfin-web 只对 `.mks` 里的 VobSub 声明能自己画）。
  判定规则 `graphic_sub_codecs` 本版不改。
- 回滚：配置页关掉这一项（不用重启，新打开的页面不再注入）；或者换回旧 DLL 并重启 Jellyfin。
  **已经被写成「开」的浏览器不会自动变回去**，要变回去得用户自己在「设置 → 字幕」里关，或者另发一版脚本写成「关」（换标记 `-v2`）。
- 风险：这是 jellyfin-web 的实验性渲染器，性能差的设备上 4K 叠 PGS 可能卡顿；第一次放某部片时服务端要先从原片里抽字幕轨
  （只复制，不转码）；播放出错重试（`isRetry`）时网页不声明能画 PGS，会退回烧字幕。
- **已验证 / 未验证**：Node 单测覆盖写入 / 标记 / 出错；CI e2e（真 Jellyfin 12.4 + File Transformation）覆盖注入位置、开关、脚本接口。
  **没验证**：浏览器里实际起播带 PGS 字幕的片子（上线后实测）。

## 开发

本机不编译不跑测试（Owner 2026-11-19），全部在 GitHub Actions：

- `Jellyfin.Plugin.TranscodeOffload.Tests`：规则判定、规格和文件名、台账状态机、成品校验、版本链接决策（含默认播放）、
  链接日志核对（`LinkAuditTests`）、台账持久化（含链接日志）、HTTP 客户端、管理员提交 / 重试拿到锁后才看总开关（`OffloadEngineGateTests`）、
  调度服务挂起（`hold`）的兼容性和手机状态反序列化（`HoldCompatTests`）、按客户端能力选版本的排序规则（`DirectPlayOrderTests`）
  和 PlaybackInfo 过滤器的生效条件 / 异常兜底 / 注册进 MVC 全局过滤器（`PlaybackInfoFilterTests`）、
  网页脚本注入（选版本 / 默认 PGS 渲染）/ 开关 / 向 File Transformation 注册（`WebScriptInjectorTests`）、
  文件已删除的待人工标记什么时候清、目录读不了 / 挂载断了 / 空目录时不误清（`MissingFlagPrunerTests`）。
- `web-tests/`：网页脚本纯函数的 Node 单测（`node --test plugin/web-tests/`），在 `build-test` 里跑。
- `e2e-playbackinfo` job（矩阵：装 / 不装 File Transformation 12.4）：拉 `jellyfin/jellyfin:12.4`，装上本插件，
  用 jellyfin-ffmpeg 生成一部两版本的测试片，跑 `e2e/playbackinfo_e2e.py`：开关关时 Jellyfin 把放不了的原片钉第一（缺口复现）；
  服务端开关开时成品排第一、都能放原片第一、都不能放不变、带 `MediaSourceId` 不改；关回去恢复；网页脚本注入按开关生效。
- `FakeBackendContractTests`：CI 先起 `python/fake_backend.py`（按 `api/openapi.json` 校验请求），
  插件的 HTTP 客户端和状态机对它跑一遍提交 / 幂等 / 冲突 / 422 / 401 / 取消 / 跑完。

## 已知限制

- 成品当主版本后，原片条目上的观看记录 / 进度不迁移到成品条目（库里约 20 条观看记录）。
- 条目在 Jellyfin 里已经属于别的版本组时不自动链接，标为 `link_conflict` 给人看。
- Jellyfin 按文件名归组时插件改不了默认播放（12.4 没有接口，改数据库下次扫库会被冲掉）。默认播的不是成品的（原片与文件夹同名，
  或不同名但排序在成品前面）标 `default_is_source`，用户手动选成品版本（Owner 2026-12-10 决定接受，不改原片文件名、不改成品命名）；
  开着播放时自动选版本时按开关口径不算待人工，能不能自动换取决于客户端和开着哪个子开关（M-811）。
- 「待人工」标记的文件删掉后，标记在下一轮完整扫描（计划任务或扫库后的扫描）结束时清掉（M-816），下面全部满足才清：
  ① 这一轮 Jellyfin 返回的电影 / 剧集里没有这个路径（Jellyfin 扫库已经移除了条目）；② 查文件得到「明确不存在」
  （ENOENT / ENOTDIR；I/O 错误、超时、没权限都算读不了，不清）；③ 路径在某个媒体库根目录下，从文件所在目录往上（最多到根目录），
  途经的目录都明确不存在（整个文件夹删了），第一个读得到的目录列得出来、不是空的，并且列表里没有通往这个文件的那一级名字。
  任何一级读不了就不清；只认这条路径自己的上级目录，不拿别的目录（例如同剧另一季）作证；空目录不算证据（没挂上的挂载点就是空目录），
  所以文件夹里最后一个文件删掉、文件夹留着时不清，等文件夹也删了再清。Jellyfin 这一轮没返回任何条目、或读不到媒体库根目录时整轮不清。
  Jellyfin 还没扫到删除（条目还在）时标记照旧留着，等扫库后的那一轮扫描再清。只清标记，不动台账里的任务行；插件总开关关着时扫描不跑，也不清。
- 原片被移动或改名（例如片库整理）后，台账里这一单还按旧路径找原片：每天对账找不到 → 退回 AwaitingLink（备注「版本链接丢了」）→
  下一轮跟踪发现旧路径的文件也不在 → `source_missing`、进 Failed。不触发扫库，也不会重新转码（新路径的原片已经和成品同组时，
  扫描按「同一条目里已经有能直接播放的版本」跳过）；只是台账里多一条失败单，需要人看一眼。插件不跟着改路径（M-832 只说明，没处理）。
- 以上默认播放的判断依据是 12.4 源码（`BaseItem.GetMediaSources` 把条目自己排第一、`VideoListResolver` 的主版本选择），
  在临时 Jellyfin 实例上实测之前算**未验证**。
- 文本字幕由转码服务写成外挂字幕；图形字幕（PGS 等）手机端不做 OCR，记在任务备注里。
