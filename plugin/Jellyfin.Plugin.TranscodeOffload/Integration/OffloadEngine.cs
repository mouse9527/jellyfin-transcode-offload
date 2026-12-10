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
    private JobLedger? _ledger;
    private DateTime _lastScanRequest = DateTime.MinValue;

    public OffloadEngine(ILibraryManager library, IHttpClientFactory httpFactory, FfprobeRunner ffprobe, VersionLinker linker, ILogger<OffloadEngine> logger)
    {
        _library = library;
        _httpFactory = httpFactory;
        _ffprobe = ffprobe;
        _linker = linker;
        _logger = logger;
    }

    private static PluginConfiguration Config => Plugin.Instance?.Configuration ?? new PluginConfiguration();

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
            for (var i = 0; i < items.Count; i++)
            {
                ct.ThrowIfCancellationRequested();
                if (items[i] is Video video)
                {
                    try
                    {
                        if (await ConsiderAsync(video, rules, cfg, service, submitted < cfg.MaxSubmitPerRun, ct).ConfigureAwait(false))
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

            Ledger.Save();
            _logger.LogInformation("离线转码扫描：{Total} 个条目，新提交 {Count} 个", items.Count, submitted);
            return submitted;
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task<bool> ConsiderAsync(Video item, RuleSet rules, PluginConfiguration cfg, ITranscodeService service, bool maySubmit, CancellationToken ct)
    {
        var path = item.Path;
        if (string.IsNullOrEmpty(path) || item.ExtraType is not null || !File.Exists(path))
        {
            return false;
        }

        if (TargetPlanner.IsOutputName(Path.GetFileNameWithoutExtension(path)))
        {
            return false; // 我们自己的成品
        }

        var existing = Ledger.FindBySource(path);
        if (existing is not null)
        {
            return false; // 已经在台账里（包括失败的：失败的在页面上手动重试）
        }

        var now = DateTime.UtcNow;
        if (File.GetLastWriteTimeUtc(path) > now.AddMinutes(-rules.MinFileAgeMinutes))
        {
            return false; // 可能还在拷贝
        }

        var facts = MediaFactsReader.Read(item);
        var verdict = RuleEvaluator.Evaluate(facts, rules);
        if (verdict.Tier == Tier.Unknown || verdict.Tier == Tier.Unsupported)
        {
            Ledger.SetFlag(path, verdict.Tier == Tier.Unknown ? "no_stream_info" : "unsupported_container", verdict.Hits, now);
            return false;
        }

        if (!RuleEvaluator.ShouldTranscode(verdict, rules))
        {
            Ledger.ClearFlag(path);
            return false;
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
                return false;
            }
        }

        var plan = TargetPlanner.Make(facts, rules);
        if (!plan.Ok)
        {
            Ledger.SetFlag(path, plan.Reason ?? "cannot_plan", verdict.Hits, now);
            return false;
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
            return false;
        }

        if (!maySubmit)
        {
            return false; // 这一轮提交数到上限了，下一轮再说
        }

        await SubmitAsync(entry, service, ct).ConfigureAwait(false);
        Ledger.Upsert(entry);
        return true;
    }

    private async Task SubmitAsync(LedgerEntry entry, ITranscodeService service, CancellationToken ct)
    {
        var request = new JobRequest
        {
            Id = entry.JobId,
            Source = new JobSource { Path = entry.SourcePath, SizeBytes = entry.SourceSize },
            Output = new JobOutput { Basename = entry.Basename },
            Target = entry.Target,
            Priority = entry.Priority,
        };
        var now = DateTime.UtcNow;
        try
        {
            var remote = await service.SubmitAsync(request, ct).ConfigureAwait(false);
            JobStateMachine.ApplyRemote(entry, remote, now, Config.MaxAttempts);
            _logger.LogInformation("已提交离线转码 {Path} → {Label}（{Id}）", entry.SourcePath, entry.Label, entry.JobId);
        }
        catch (TranscodeServiceException ex)
        {
            JobStateMachine.ApplySubmitError(entry, ex.Code, ex.Message, ex.Retryable, now);
            _logger.LogWarning("提交 {Path} 失败：{Code} {Message}", entry.SourcePath, ex.Code, ex.Message);
        }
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
                            var d = await _linker.TryLinkAsync(e.SourcePath, e.OutputPath ?? e.ExpectedOutputPath, cfg.PreferOutputAsDefault, ct).ConfigureAwait(false);
                            JobStateMachine.ApplyLink(e, d, now);
                            if (d == LinkDecision.Wait && e.VerifiedUtc < now.AddMinutes(-10))
                            {
                                waitingForIndex = true;
                            }

                            if (d == LinkDecision.Conflict)
                            {
                                Ledger.SetFlag(e.SourcePath, "link_conflict", e.Hits, now);
                            }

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
            foreach (var e in Ledger.Entries().Where(x => x.State == EntryState.Done))
            {
                var facts = _linker.Inspect(e.SourcePath, e.OutputPath ?? e.ExpectedOutputPath, Config.PreferOutputAsDefault, out _, out _);
                if (!facts.OutputListedBySource && !facts.SameItem)
                {
                    e.State = EntryState.AwaitingLink;
                    e.UpdatedUtc = now;
                    e.Notes.Add("对账发现版本链接丢了，重新挂");
                }
            }

            Ledger.Save();
        }
        finally
        {
            _gate.Release();
        }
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

    public async Task<bool> RetryAsync(string key, CancellationToken ct)
    {
        await _gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var e = Ledger.Find(key);
            if (e is null || (e.State != EntryState.Failed && e.State != EntryState.Cancelled))
            {
                return false;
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
                await SubmitAsync(e, CreateService(), ct).ConfigureAwait(false);
            }

            Ledger.Save();
            return true;
        }
        finally
        {
            _gate.Release();
        }
    }

    public LedgerData Snapshot() => Ledger.Snapshot();

}
