using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using Jellyfin.Data.Enums;
using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Core;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.TranscodeOffload.Integration;

/// <summary>
/// 插件的主流程。所有对台账和版本链接的操作都经过同一把锁串行执行（计划任务、后台跟踪、页面按钮可能同时触发）。
/// 片库对 Jellyfin 只读：插件只读文件、只写 Jellyfin 自己的数据库和插件数据目录，成品由转码服务（手机）写。
/// </summary>
public sealed class OffloadEngine : IDisposable
{
    private readonly ILibraryManager _library;
    private readonly IHttpClientFactory _httpFactory;
    private readonly FfprobeRunner _ffprobe;
    private readonly VersionLinker _linker;
    private readonly ILogger<OffloadEngine> _logger;
    private readonly SemaphoreSlim _gate = new(1, 1);

    // 测试接缝：为 null 时用插件配置 / 插件数据目录的台账 / HTTP 转码服务（生产路径）
    private readonly Func<PluginConfiguration>? _configOverride;
    private readonly Func<ITranscodeService>? _serviceOverride;
    private JobLedger? _ledger;
    private DateTime _lastScanRequest = DateTime.MinValue;

    // 这一轮（扫描 / 跟踪 / 页面重试）已经收到过 503 draining：后面的提交不再发请求，直接按稍后重试处理
    private bool _serviceDraining;

    // 已经记过一条「转码服务暂停接单」日志：drain 期间不重复记，恢复时记一条
    private bool _drainLogged;

    public OffloadEngine(ILibraryManager library, IHttpClientFactory httpFactory, FfprobeRunner ffprobe, VersionLinker linker, ILogger<OffloadEngine> logger)
        : this(library, httpFactory, ffprobe, linker, logger, null, null, null)
    {
    }

    /// <summary>测试用：指定配置、台账和转码服务（依赖注入只用上面的 public 构造函数）。</summary>
    internal OffloadEngine(
        ILibraryManager library,
        IHttpClientFactory httpFactory,
        FfprobeRunner ffprobe,
        VersionLinker linker,
        ILogger<OffloadEngine> logger,
        Func<PluginConfiguration>? config,
        JobLedger? ledger,
        Func<ITranscodeService>? service)
    {
        _library = library;
        _httpFactory = httpFactory;
        _ffprobe = ffprobe;
        _linker = linker;
        _logger = logger;
        _configOverride = config;
        _ledger = ledger;
        _serviceOverride = service;
    }

    private PluginConfiguration Config => _configOverride?.Invoke() ?? Plugin.Instance?.Configuration ?? new PluginConfiguration();

    /// <summary>测试用：让测试先占住锁，验证「等锁的调用拿到锁后才读 Enabled」。</summary>
    internal SemaphoreSlim Gate => _gate;

    public JobLedger Ledger
    {
        get
        {
            if (_ledger is null)
            {
                var dir = Plugin.Instance?.DataFolderPath ?? Path.GetTempPath();
                _ledger = new JobLedger(Path.Combine(dir, "ledger.json"));
            }

            return _ledger;
        }
    }

    public void Dispose() => _gate.Dispose();

    public ITranscodeService CreateService()
    {
        if (_serviceOverride is not null)
        {
            return _serviceOverride();
        }

        var cfg = Config;
        var http = _httpFactory.CreateClient("TranscodeOffload");
        http.Timeout = TimeSpan.FromSeconds(30);
        return new HttpTranscodeService(http, new Uri(cfg.ServiceUrl), () => ReadToken(cfg));
    }

    internal static string? ReadToken(PluginConfiguration cfg)
    {
        if (!string.IsNullOrWhiteSpace(cfg.TokenEnvVar))
        {
            var env = Environment.GetEnvironmentVariable(cfg.TokenEnvVar);
            if (!string.IsNullOrWhiteSpace(env))
            {
                return env.Trim();
            }
        }

        try
        {
            if (!string.IsNullOrWhiteSpace(cfg.TokenFile) && File.Exists(cfg.TokenFile))
            {
                return File.ReadAllText(cfg.TokenFile).Trim();
            }
        }
        catch (IOException)
        {
        }
        catch (UnauthorizedAccessException)
        {
        }

        return null;
    }

    // ------------------------------------------------------------------ 扫描：找超规格的片子并提交

    public async Task<int> SweepAsync(IProgress<double>? progress, CancellationToken ct)
    {
        var cfg = Config;
        if (!cfg.Enabled)
        {
            progress?.Report(100);
            return 0;
        }

        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var rules = RuleSet.Load(cfg.RulesJson);
            var service = CreateService();
            var items = _library.GetItemList(new InternalItemsQuery
            {
                IncludeItemTypes = new[] { BaseItemKind.Movie, BaseItemKind.Episode },
                IsVirtualItem = false,
                Recursive = true,
            });

            var submitted = 0;
            var libraryPaths = new List<string>(items.Count);
            _serviceDraining = false;
            for (var i = 0; i < items.Count; i++)
            {
                ct.ThrowIfCancellationRequested();
                if (!string.IsNullOrEmpty(items[i].Path))
                {
                    libraryPaths.Add(items[i].Path);
                }

                if (items[i] is Video video)
                {
                    try
                    {
                        // 服务暂停接单时这一轮不再提交新片（下一轮扫描再看）；已经被拒的那一个进台账等重试
                        var maySubmit = submitted < cfg.MaxSubmitPerRun && !_serviceDraining;
                        if (await ConsiderAsync(video, rules, service, maySubmit, ct).ConfigureAwait(false))
                        {
                            submitted++;
                        }
                    }
                    catch (OperationCanceledException)
                    {
                        throw;
                    }
                    catch (Exception ex)
                    {
                        _logger.LogWarning(ex, "评估 {Path} 出错，跳过", video.Path);
                    }
                }

                progress?.Report((i + 1) * 100.0 / Math.Max(1, items.Count));
            }

            // 整轮跑完才清（中途取消会在上面抛出，走不到这里）：文件已删、Jellyfin 已移除条目的「待人工」标记（M-816）
            PruneMissingFlags(libraryPaths);
            Ledger.Save();
            _logger.LogInformation("离线转码扫描：{Total} 个条目，新提交 {Count} 个", items.Count, submitted);
            return submitted;
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>
    /// 「待人工」标记只在扫描评估到 Jellyfin 现有条目时才写或清；文件删掉、Jellyfin 扫库把条目移除后，扫描再也走不到那个路径，
    /// 标记会一直留着（M-816）。整轮扫描后按 <see cref="MissingFlagPruner"/> 的条件清掉：Jellyfin 这一轮没有这个路径、文件明确不存在、
    /// 上一级读得到的目录列出来不含它（读不了、空目录、NAS 挂载断了都不清）。
    /// </summary>
    private void PruneMissingFlags(List<string> libraryPaths)
    {
        List<string> roots;
        try
        {
            roots = _library.GetVirtualFolders()
                .SelectMany(f => f.Locations ?? Array.Empty<string>())
                .ToList();
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "读不到媒体库根目录，这一轮不清已删除文件的待人工标记");
            return;
        }

        foreach (var f in MissingFlagPruner.Prune(Ledger, libraryPaths, roots, new FileSystemProbe()))
        {
            _logger.LogInformation("文件已删除、Jellyfin 里也没有这个条目，清掉待人工标记 {Reason}：{Path}", f.Reason, f.Path);
        }
    }

    private async Task<bool> ConsiderAsync(Video item, RuleSet rules, ITranscodeService service, bool maySubmit, CancellationToken ct)
    {
        var ev = EvaluateItem(item, rules, DateTime.UtcNow);
        if (ev.Verdict != ItemVerdict.Ready || ev.Entry is null)
        {
            return false;
        }

        if (!maySubmit)
        {
            return false; // 这一轮提交数到上限了，下一轮再说
        }

        var entry = ev.Entry;
        var counted = await SubmitAsync(entry, service, ct).ConfigureAwait(false);
        Ledger.Upsert(entry);
        return counted;
    }

    /// <summary>
    /// 单个条目按规则和台账判断（扫描和「立即提交」共用同一套，不另写规则）。会更新「需要人工看」的标记；
    /// 同名成品已经在时直接以校验中写进台账（和以前的扫描一样）。不提交、不落盘，由调用方负责。
    /// </summary>
    private ItemEvaluation EvaluateItem(Video item, RuleSet rules, DateTime now)
    {
        var path = item.Path;
        if (item.ExtraType is not null)
        {
            return ItemEvaluation.Skip("is_extra", "这是附加内容（预告、花絮等），不转");
        }

        if (string.IsNullOrEmpty(path) || !File.Exists(path))
        {
            return ItemEvaluation.Skip("source_missing", "原片文件不存在或读不到：" + path);
        }

        if (TargetPlanner.IsOutputName(Path.GetFileNameWithoutExtension(path)))
        {
            return ItemEvaluation.Skip("is_output", "这是插件转出来的成品"); // 我们自己的成品
        }

        var existing = Ledger.FindBySource(path);
        if (existing is not null)
        {
            // 已经在台账里（包括失败的：失败的在页面上手动重试）
            var hint = existing.State is EntryState.Failed or EntryState.Cancelled ? "，要重新提交请用「重试」" : string.Empty;
            return new ItemEvaluation
            {
                Verdict = ItemVerdict.InLedger,
                Code = "already_in_ledger",
                Message = "台账里已经有这部片（状态 " + existing.State + "）" + hint,
                Entry = existing,
            };
        }

        if (File.GetLastWriteTimeUtc(path) > now.AddMinutes(-rules.MinFileAgeMinutes))
        {
            // 可能还在拷贝
            return ItemEvaluation.Skip("source_too_new", "原片 " + rules.MinFileAgeMinutes + " 分钟内改过，可能还在拷贝，稍后再提交");
        }

        var facts = MediaFactsReader.Read(item);
        var verdict = RuleEvaluator.Evaluate(facts, rules);
        if (verdict.Tier == Tier.Unknown || verdict.Tier == Tier.Unsupported)
        {
            var flag = verdict.Tier == Tier.Unknown ? "no_stream_info" : "unsupported_container";
            Ledger.SetFlag(path, flag, verdict.Hits, now);
            return ItemEvaluation.Skip(flag, verdict.Tier == Tier.Unknown
                ? "Jellyfin 里没有这部片的流信息，已列进「需要人工看的片子」"
                : "容器不支持（光盘镜像等），已列进「需要人工看的片子」");
        }

        if (!RuleEvaluator.ShouldTranscode(verdict, rules))
        {
            Ledger.ClearFlag(path);
            return ItemEvaluation.Skip("not_needed", "按规则不需要转码（档位 " + verdict.TierName
                + (verdict.Hits.Count > 0 ? "，命中 " + string.Join(", ", verdict.Hits) : string.Empty) + "）");
        }

        // 同一条目里已经有能直接播放的版本（之前转过、或人工放的）就不转
        foreach (var other in item.GetAllVersions())
        {
            if (other.Id.Equals(item.Id) || string.IsNullOrEmpty(other.Path))
            {
                continue;
            }

            if (TargetPlanner.IsOutputName(Path.GetFileNameWithoutExtension(other.Path))
                || RuleEvaluator.Evaluate(MediaFactsReader.Read(other), rules).Tier == Tier.None)
            {
                return ItemEvaluation.Skip("has_playable_version", "同一条目里已经有能直接播放的版本：" + other.Path);
            }
        }

        var plan = TargetPlanner.Make(facts, rules);
        if (!plan.Ok)
        {
            var reason = plan.Reason ?? "cannot_plan";
            Ledger.SetFlag(path, reason, verdict.Hits, now);
            return ItemEvaluation.Skip(reason, "定不出成品规格（" + reason + "），已列进「需要人工看的片子」");
        }

        Ledger.ClearFlag(path);
        var dir = Path.GetDirectoryName(path) ?? string.Empty;
        var expected = Path.Combine(dir, plan.Basename + ".mp4");
        var key = JobLedger.KeyFor(path, plan.Label);
        var entry = new LedgerEntry
        {
            Key = key,
            SourcePath = path,
            SourceItemId = item.Id.ToString("N"),
            Name = item.Name ?? Path.GetFileNameWithoutExtension(path),
            Label = plan.Label,
            Basename = plan.Basename,
            ExpectedOutputPath = expected,
            JobId = JobLedger.JobIdFor(key, 1),
            Attempt = 1,
            CreatedUtc = now,
            UpdatedUtc = now,
            Priority = item.DateCreated > now.AddDays(-rules.NewItemDays) ? rules.NewItemPriority : 0,
            SourceSize = facts.SizeBytes,
            SourceDurationSeconds = facts.DurationSeconds,
            Hits = verdict.Hits.ToList(),
            Target = plan.Target!,
        };

        if (File.Exists(expected))
        {
            // 成品已经在了（之前转好、或 M-707 那样手工放的同名文件）：不再转，直接校验后挂版本
            entry.OutputPath = expected;
            entry.State = EntryState.Verifying;
            entry.Notes.Add("成品已存在，没有重新提交");
            Ledger.Upsert(entry);
            return new ItemEvaluation
            {
                Verdict = ItemVerdict.OutputExists,
                Code = "output_exists",
                Message = "成品已存在，没有重新提交，直接校验后挂版本",
                Entry = entry,
            };
        }

        return new ItemEvaluation { Verdict = ItemVerdict.Ready, Entry = entry };
    }

    /// <returns>false：转码服务暂停接单（drain），没交上，已按稍后重试处理（不算这一轮的提交数）。</returns>
    private async Task<bool> SubmitAsync(LedgerEntry entry, ITranscodeService service, CancellationToken ct)
    {
        var request = new JobRequest
        {
            Id = entry.JobId,
            Source = new JobSource
            {
                Path = entry.SourcePath,
                SizeBytes = entry.SourceSize,
                DurationSeconds = entry.SourceDurationSeconds is double d && d > 0 ? d : null,
            },
            Output = new JobOutput { Basename = entry.Basename },
            Target = entry.Target,
            Priority = entry.Priority,
        };
        var now = DateTime.UtcNow;
        if (_serviceDraining)
        {
            JobStateMachine.ApplyServiceDraining(entry, now);
            return false;
        }

        try
        {
            var remote = await service.SubmitAsync(request, ct).ConfigureAwait(false);
            JobStateMachine.ApplyRemote(entry, remote, now, Config.MaxAttempts);
            _logger.LogInformation("已提交离线转码 {Path} → {Label}（{Id}）", entry.SourcePath, entry.Label, entry.JobId);
            if (_drainLogged)
            {
                _drainLogged = false;
                _logger.LogInformation("转码服务已恢复接单");
            }
        }
        catch (TranscodeServiceException ex) when (ex.IsDraining)
        {
            // 暂停接单不是失败：不记错误码、不加次数、不打警告，稍后用同一个 id 重交
            _serviceDraining = true;
            JobStateMachine.ApplyServiceDraining(entry, now);
            if (!_drainLogged)
            {
                _drainLogged = true;
                _logger.LogInformation("转码服务暂停接单（drain），提交改为稍后重试（{Minutes} 分钟后再交）", JobStateMachine.SubmitRetryBackoff.TotalMinutes);
            }
            else
            {
                _logger.LogDebug("转码服务仍在暂停接单，{Path} 稍后重交", entry.SourcePath);
            }

            return false;
        }
        catch (TranscodeServiceException ex)
        {
            JobStateMachine.ApplySubmitError(entry, ex.Code, ex.Message, ex.Retryable, now);
            _logger.LogWarning("提交 {Path} 失败：{Code} {Message}", entry.SourcePath, ex.Code, ex.Message);
        }

        return true;
    }

    // ------------------------------------------------------------------ 跟踪：查进度、校验、挂版本、到点重试

    public async Task TrackOnceAsync(CancellationToken ct)
    {
        var cfg = Config;
        if (!cfg.Enabled)
        {
            return;
        }

        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var service = CreateService();
            var now = DateTime.UtcNow;
            var waitingForIndex = false;
            var autoSelect = DirectPlaySwitches.AnyActive(cfg);
            _serviceDraining = false;
            foreach (var e in Ledger.Entries())
            {
                ct.ThrowIfCancellationRequested();
                try
                {
                    switch (e.State)
                    {
                        case EntryState.Submitted:
                            var remote = await service.GetJobAsync(e.JobId, ct).ConfigureAwait(false);
                            if (remote is null)
                            {
                                JobStateMachine.ApplyMissing(e, now, cfg.MaxAttempts);
                            }
                            else
                            {
                                JobStateMachine.ApplyRemote(e, remote, now, cfg.MaxAttempts);
                            }

                            break;
                        case EntryState.RetryWait when JobStateMachine.RetryDue(e, now):
                            JobStateMachine.PrepareResubmit(e, now);
                            await SubmitAsync(e, service, ct).ConfigureAwait(false);
                            break;
                        case EntryState.Verifying:
                            await VerifyAsync(e, ct).ConfigureAwait(false);
                            break;
                        case EntryState.AwaitingLink:
                            if (e.Link is { Interrupted: true })
                            {
                                // 上次链接做了一半（Jellyfin 重启、异常）：先撤回原样，再按现状重新判断
                                await _linker.RollbackAsync(e.Link, Ledger.Save, ct).ConfigureAwait(false);
                                e.Notes.Add("上次版本链接中断（做到 " + e.Link.Step + "），已撤回原样后重做");
                            }

                            var d = await _linker.TryLinkAsync(e, cfg.PreferOutputAsDefault, Ledger.Save, ct).ConfigureAwait(false);
                            JobStateMachine.ApplyLink(e, d, now, autoSelect);
                            // 台账缺成品路径的单子永远等不到索引：不为它触发扫库（审查 R1）
                            if (d == LinkDecision.Wait && e.VerifiedUtc < now.AddMinutes(-10) && !LinkInspector.Blank(e.OutputPath ?? e.ExpectedOutputPath))
                            {
                                waitingForIndex = true;
                            }

                            // 开着自动选版本（M-776）时 default_is_source 不进待人工，只清这个原因的标记（M-811）
                            JobStateMachine.ApplyLinkFlags(Ledger, e, d, autoSelect, now);

                            break;
                    }
                }
                catch (TranscodeServiceException ex)
                {
                    // 连不上转码服务：状态不动，下一轮再查
                    e.ErrorCode = ex.Code;
                    e.ErrorMessage = ex.Message;
                }
                catch (OperationCanceledException)
                {
                    throw;
                }
                catch (Exception ex)
                {
                    _logger.LogWarning(ex, "跟踪 {Path} 出错", e.SourcePath);
                }
            }

            // 开关改过以后，已有的 default_is_source 标记和说明跟着改（M-811）
            JobStateMachine.SyncSourceDefaultFlags(Ledger, autoSelect, now);
            Ledger.Save();
            if (waitingForIndex && cfg.ScanCooldownMinutes > 0 && _lastScanRequest < now.AddMinutes(-cfg.ScanCooldownMinutes))
            {
                // NFS 上没有文件变化通知，新成品要等扫库才进库；限频触发一次
                _lastScanRequest = now;
                _logger.LogInformation("有成品等 Jellyfin 索引，触发一次媒体库扫描");
                _library.QueueLibraryScan();
            }
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task VerifyAsync(LedgerEntry e, CancellationToken ct)
    {
        var path = e.OutputPath ?? e.ExpectedOutputPath;
        var json = await _ffprobe.ProbeAsync(path, ct).ConfigureAwait(false);
        if (json is null)
        {
            JobStateMachine.ApplyVerify(e, null, DateTime.UtcNow);
            return;
        }

        var problems = OutputVerifier.Verify(OutputVerifier.Parse(json), e.Target, e.SourceDurationSeconds);
        JobStateMachine.ApplyVerify(e, problems, DateTime.UtcNow);
        if (problems.Count > 0)
        {
            _logger.LogWarning("成品 {Path} 校验不过：{Problems}", path, string.Join("; ", problems));
        }
    }

    // ------------------------------------------------------------------ 对账：链接被扫库或整理目录弄丢了就补回来

    public async Task ReconcileAsync(CancellationToken ct)
    {
        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var now = DateTime.UtcNow;
            var cfg = Config;
            var autoSelect = DirectPlaySwitches.AnyActive(cfg);
            foreach (var e in Ledger.Entries().Where(x => x.State == EntryState.Done))
            {
                // 和跟踪挂版本同一套判断：原片被降为备用版本（成品当主版本）也算已归组，不再误判「链接丢了」（M-831）
                var facts = _linker.Inspect(e, cfg.PreferOutputAsDefault);
                if (!VersionLinkPlanner.IsGrouped(facts))
                {
                    e.State = EntryState.AwaitingLink;
                    e.UpdatedUtc = now;
                    e.Notes.Add("对账发现版本链接丢了，重新挂");
                }
                else
                {
                    // 已归组：按现状复核默认播放的标记。默认不是成品（Owner 已接受）就补上 default_is_source，变成成品了就清掉；状态保持完成。
                    // 开着自动选版本（M-776）时只在单子上记，不进待人工（M-811）
                    var d = VersionLinkPlanner.Decide(facts);
                    if (d == LinkDecision.GroupedSourceDefault && e.ErrorCode != JobStateMachine.SourceDefaultCode)
                    {
                        JobStateMachine.ApplyLink(e, d, now, autoSelect);
                        if (!autoSelect)
                        {
                            Ledger.SetFlag(e.SourcePath, JobStateMachine.SourceDefaultCode, e.Hits, now);
                        }

                        e.Notes.Add(autoSelect
                            ? "对账发现默认播放的不是成品（已接受），标 default_is_source；已开自动选版本，不算待人工"
                            : "对账发现默认播放的不是成品（已接受），标 default_is_source");
                    }
                    else if (d == LinkDecision.AlreadyGrouped && e.ErrorCode == JobStateMachine.SourceDefaultCode)
                    {
                        JobStateMachine.ApplyLink(e, d, now);
                        Ledger.ClearFlag(e.SourcePath);
                        e.Notes.Add("对账发现默认播放已经是成品，清掉 default_is_source");
                    }
                }
            }

            JobStateMachine.SyncSourceDefaultFlags(Ledger, autoSelect, now);
            Ledger.Save();
        }
        finally
        {
            _gate.Release();
        }
    }

    // ------------------------------------------------------------------ 停用 / 卸载前：撤销链接、核对

    /// <summary>每条插件做过（或做了一半）的版本链接按日志核对现状；Jellyfin 按文件名归组的条目插件没改数据库，列出来但不用撤。</summary>
    public async Task<List<LinkAuditRow>> AuditLinksAsync(CancellationToken ct)
    {
        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var rows = new List<LinkAuditRow>();
            foreach (var e in Ledger.Entries())
            {
                if (e.Link is null)
                {
                    if (e.LinkMode == "jellyfin")
                    {
                        rows.Add(new LinkAuditRow { Key = e.Key, Name = e.Name, Mode = "jellyfin", Status = "jellyfin_grouping" });
                    }

                    continue;
                }

                var (status, problems) = _linker.Audit(e.Link);
                rows.Add(new LinkAuditRow
                {
                    Key = e.Key,
                    Name = e.Name,
                    Mode = e.Link.Mode,
                    Step = e.Link.Step,
                    PrimaryId = e.Link.PrimaryId,
                    PrimaryPath = e.Link.PrimaryPath,
                    AlternateId = e.Link.AlternateId,
                    AlternatePath = e.Link.AlternatePath,
                    Refs = e.Link.Refs,
                    Status = status,
                    Problems = problems,
                });
            }

            return rows;
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>
    /// 停用 / 卸载前用：先关掉插件（不再提交、不再链接），再把插件做过的每条链接（含做了一半的）按日志撤回原样，
    /// 台账里这些条目记为已取消（unlinked）。返回撤销后的核对结果。成品文件不删（删不删由 Owner 定）。
    /// </summary>
    public async Task<List<LinkAuditRow>> UnlinkAllAsync(CancellationToken ct)
    {
        if (Plugin.Instance is { } plugin)
        {
            plugin.Configuration.Enabled = false;
            plugin.SaveConfiguration();
        }

        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var now = DateTime.UtcNow;
            foreach (var e in Ledger.Entries().Where(x => x.Link is not null && x.Link.Step != LinkJournal.RolledBack))
            {
                await _linker.RollbackAsync(e.Link!, Ledger.Save, ct).ConfigureAwait(false);
                e.State = EntryState.Cancelled;
                e.LinkMode = null;
                e.ErrorCode = "unlinked";
                e.ErrorMessage = "停用插件前撤销了版本链接";
                e.UpdatedUtc = now;
                Ledger.Save();
            }
        }
        finally
        {
            _gate.Release();
        }

        return await AuditLinksAsync(ct).ConfigureAwait(false);
    }

    // ------------------------------------------------------------------ 页面按钮

    public async Task<bool> CancelAsync(string key, CancellationToken ct)
    {
        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var e = Ledger.Find(key);
            if (e is null)
            {
                return false;
            }

            var now = DateTime.UtcNow;
            if (e.State == EntryState.Submitted)
            {
                // 先让转码服务取消；失败会抛出，台账保持原样（任务还在服务端跑）
                await CreateService().CancelJobAsync(e.JobId, ct).ConfigureAwait(false);
                e.CancelRequested = true;
            }

            if (e.State is EntryState.Submitted or EntryState.RetryWait or EntryState.Verifying or EntryState.AwaitingLink)
            {
                e.State = EntryState.Cancelled;
                e.UpdatedUtc = now;
            }

            Ledger.Save();
            return true;
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>
    /// 管理员重试失败 / 取消的条目。先拿锁，拿到锁之后再看总开关：关着就返回 <see cref="RetryResult.Disabled"/>，不提交、不改台账
    /// （「撤销全部链接并关闭插件」先关开关再等锁，已经在等锁的重试拿到锁后同样被拦下）。
    /// </summary>
    public async Task<RetryResult> RetryAsync(string key, CancellationToken ct)
    {
        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            if (!Config.Enabled)
            {
                return RetryResult.Disabled;
            }

            var e = Ledger.Find(key);
            if (e is null || (e.State != EntryState.Failed && e.State != EntryState.Cancelled))
            {
                return RetryResult.NotFound;
            }

            var now = DateTime.UtcNow;
            if (e.OutputPath is not null && File.Exists(e.OutputPath))
            {
                // 成品在：只重做校验和挂版本
                e.State = EntryState.Verifying;
                e.VerifyFailures = 0;
                e.UpdatedUtc = now;
            }
            else
            {
                JobStateMachine.PrepareResubmit(e, now, force: true);
                _serviceDraining = false;
                await SubmitAsync(e, CreateService(), ct).ConfigureAwait(false);
            }

            Ledger.Save();
            return RetryResult.Retried;
        }
        finally
        {
            _gate.Release();
        }
    }

    // ------------------------------------------------------------------ 管理员：立即提交指定的一部片

    internal const string DisabledCode = "disabled";
    internal const string DisabledMessage = "插件总开关关着（可能刚被「撤销全部链接并关闭插件」关掉）：没有提交，台账没动";

    /// <summary>
    /// 立即按规则评估并提交 Jellyfin 里的指定条目：和扫描用同一套判断和台账流程（<see cref="EvaluateItem"/>），但不受 MaxSubmitPerRun 限制。
    /// 只认扫描范围内的条目（电影、剧集）。
    /// </summary>
    public Task<SubmitItemResult> SubmitItemAsync(Guid itemId, CancellationToken ct)
        => SubmitItemCoreAsync(
            (rules, now) =>
            {
                var item = _library.GetItemById(itemId);
                if (item is null)
                {
                    return null;
                }

                if (item is not Video video || item is not (Movie or Episode))
                {
                    return ItemEvaluation.Skip("unsupported_item_type", "只转电影和剧集（和扫描范围一致），这个条目是 " + item.GetType().Name);
                }

                return EvaluateItem(video, rules, now);
            },
            ct);

    /// <summary>
    /// 「立即提交」的主体（测试直接调，传入评估函数代替 Jellyfin 条目查找）。先拿锁，拿到锁之后再看总开关：
    /// 关着就返回 Disabled，不评估、不提交、不改台账。评估函数在锁内调用；返回 null 表示条目不存在。
    /// </summary>
    internal async Task<SubmitItemResult> SubmitItemCoreAsync(Func<RuleSet, DateTime, ItemEvaluation?> evaluate, CancellationToken ct)
    {
        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var cfg = Config;
            if (!cfg.Enabled)
            {
                return new SubmitItemResult { Status = SubmitItemStatus.Disabled, Code = DisabledCode, Message = DisabledMessage };
            }

            var rules = RuleSet.Load(cfg.RulesJson);
            var ev = evaluate(rules, DateTime.UtcNow);
            if (ev is null)
            {
                return new SubmitItemResult { Status = SubmitItemStatus.NotFound, Code = "not_found", Message = "Jellyfin 里没有这个条目" };
            }

            if (ev.Verdict == ItemVerdict.Ready && ev.Entry is not null)
            {
                // 管理员点名要转：不看这一轮的提交上限；drain 标记按这一次重新判断
                var entry = ev.Entry;
                _serviceDraining = false;
                await SubmitAsync(entry, CreateService(), ct).ConfigureAwait(false);
                Ledger.Upsert(entry);
                Ledger.Save();
                _logger.LogInformation("管理员立即提交 {Path}：台账状态 {State}", entry.SourcePath, entry.State);
                return new SubmitItemResult { Status = SubmitItemStatus.Submitted, Entry = Ledger.SnapshotEntry(entry.Key) };
            }

            // 评估可能更新了「需要人工看」的标记，或以校验中写进了台账
            Ledger.Save();
            if (ev.Verdict == ItemVerdict.OutputExists && ev.Entry is not null)
            {
                return new SubmitItemResult { Status = SubmitItemStatus.OutputExists, Code = ev.Code, Message = ev.Message, Entry = Ledger.SnapshotEntry(ev.Entry.Key) };
            }

            if (ev.Verdict == ItemVerdict.InLedger && ev.Entry is not null)
            {
                return new SubmitItemResult { Status = SubmitItemStatus.InLedger, Code = ev.Code, Message = ev.Message, Entry = Ledger.SnapshotEntry(ev.Entry.Key) };
            }

            return new SubmitItemResult { Status = SubmitItemStatus.Rejected, Code = ev.Code, Message = ev.Message };
        }
        finally
        {
            _gate.Release();
        }
    }

    public LedgerData Snapshot() => Ledger.Snapshot();

}
