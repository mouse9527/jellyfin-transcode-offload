using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Core;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using Microsoft.Extensions.Logging.Abstractions;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// 管理员「立即提交」和「重试」：先拿锁、拿到锁之后再看总开关（M-747）。
/// 「撤销全部链接并关闭插件」先关开关再等锁，已经在等锁的提交 / 重试拿到锁后必须被拦下，不能再往转码服务交任务。
/// 用测试接缝（内部构造函数 + Gate）代替 Jellyfin 的媒体库；评估函数代替按条目 id 查找。
/// </summary>
public sealed class OffloadEngineGateTests : IDisposable
{
    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tow-engine-" + Guid.NewGuid().ToString("N"));

    public void Dispose()
    {
        if (Directory.Exists(_dir))
        {
            Directory.Delete(_dir, true);
        }
    }

    /// <summary>记录提交的假转码服务：提交一律回 queued。</summary>
    private sealed class FakeService : ITranscodeService
    {
        public List<JobRequest> Submitted { get; } = new();

        public Task<Capabilities> GetCapabilitiesAsync(CancellationToken ct) => Task.FromResult(new Capabilities());

        public Task<RemoteJob> SubmitAsync(JobRequest request, CancellationToken ct)
        {
            Submitted.Add(request);
            return Task.FromResult(new RemoteJob { Id = request.Id, State = "queued" });
        }

        public Task<RemoteJob?> GetJobAsync(string id, CancellationToken ct) => Task.FromResult<RemoteJob?>(null);

        public Task<RemoteJob?> CancelJobAsync(string id, CancellationToken ct) => Task.FromResult<RemoteJob?>(null);
    }

    private (OffloadEngine Engine, PluginConfiguration Cfg, JobLedger Ledger, FakeService Service) Make(bool enabled, int maxSubmitPerRun = 20)
    {
        var cfg = new PluginConfiguration { Enabled = enabled, MaxSubmitPerRun = maxSubmitPerRun };
        var ledger = new JobLedger(Path.Combine(_dir, "ledger.json"));
        var svc = new FakeService();
        var engine = new OffloadEngine(null!, null!, null!, null!, NullLogger<OffloadEngine>.Instance, () => cfg, ledger, () => svc);
        return (engine, cfg, ledger, svc);
    }

    /// <summary>扫描评估判定「可以提交」的新行（还没进台账）。</summary>
    private static ItemEvaluation Ready() => new() { Verdict = ItemVerdict.Ready, Entry = Build.Entry() };

    private static LedgerEntry FailedEntry(JobLedger ledger)
    {
        var e = Build.Entry();
        e.State = EntryState.Failed;
        e.ErrorCode = "thermal";
        e.ErrorMessage = "过热";
        ledger.Upsert(e);
        ledger.Save();
        return e;
    }

    [Fact]
    public async Task RetryWaitingForTheGateIsRejectedWhenDisabledMeanwhile()
    {
        var (engine, cfg, ledger, svc) = Make(enabled: true);
        var e = FailedEntry(ledger);
        var before = File.ReadAllText(ledger.FilePath);

        await engine.Gate.WaitAsync();
        Task<RetryResult> pending;
        try
        {
            pending = engine.RetryAsync(e.Key, CancellationToken.None);
            Assert.False(pending.IsCompleted); // 在等锁
            cfg.Enabled = false; // 等锁期间插件被关掉（例如「撤销全部链接并关闭插件」）
        }
        finally
        {
            engine.Gate.Release();
        }

        Assert.Equal(RetryResult.Disabled, await pending);
        Assert.Empty(svc.Submitted);
        var after = ledger.Find(e.Key)!;
        Assert.Equal((EntryState.Failed, 1, JobLedger.JobIdFor(e.Key, 1), "thermal"), (after.State, after.Attempt, after.JobId, after.ErrorCode));
        Assert.Equal(before, File.ReadAllText(ledger.FilePath)); // 台账文件没动
    }

    [Fact]
    public async Task RetryWhileEnabledResubmitsWithANewId()
    {
        // 对照：开关开着时同样的重试确实会提交（上面的拦截不是因为别的原因没交）
        var (engine, _, ledger, svc) = Make(enabled: true);
        var e = FailedEntry(ledger);

        Assert.Equal(RetryResult.Retried, await engine.RetryAsync(e.Key, CancellationToken.None));
        var req = Assert.Single(svc.Submitted);
        Assert.Equal(JobLedger.JobIdFor(e.Key, 2), req.Id);
        Assert.Equal(EntryState.Submitted, ledger.Find(e.Key)!.State);
    }

    [Fact]
    public async Task RetryOfUnknownKeyIsNotFound()
    {
        var (engine, _, _, svc) = Make(enabled: true);
        Assert.Equal(RetryResult.NotFound, await engine.RetryAsync("no-such-key", CancellationToken.None));
        Assert.Empty(svc.Submitted);
    }

    [Fact]
    public async Task SubmitItemWaitingForTheGateIsRejectedWhenDisabledMeanwhile()
    {
        var (engine, cfg, ledger, svc) = Make(enabled: true);
        var evaluated = false;

        await engine.Gate.WaitAsync();
        Task<SubmitItemResult> pending;
        try
        {
            pending = engine.SubmitItemCoreAsync(
                (_, _) =>
                {
                    evaluated = true;
                    return Ready();
                },
                CancellationToken.None);
            Assert.False(pending.IsCompleted); // 在等锁
            cfg.Enabled = false;
        }
        finally
        {
            engine.Gate.Release();
        }

        var r = await pending;
        Assert.Equal(SubmitItemStatus.Disabled, r.Status);
        Assert.Equal(OffloadEngine.DisabledCode, r.Code);
        Assert.False(evaluated); // 关着时连评估都不做（不改「需要人工看」的标记）
        Assert.Empty(svc.Submitted);
        Assert.Empty(ledger.Entries());
        Assert.False(File.Exists(ledger.FilePath)); // 台账没落盘
    }

    [Fact]
    public async Task SubmitItemIsNotLimitedByMaxSubmitPerRun()
    {
        var (engine, _, ledger, svc) = Make(enabled: true, maxSubmitPerRun: 0);

        var r = await engine.SubmitItemCoreAsync((_, _) => Ready(), CancellationToken.None);

        Assert.Equal(SubmitItemStatus.Submitted, r.Status);
        var req = Assert.Single(svc.Submitted);
        Assert.Equal(Build.Entry().JobId, req.Id);
        Assert.Equal(Build.MoviePath, req.Source.Path);
        Assert.NotNull(r.Entry);
        Assert.Equal((EntryState.Submitted, "queued"), (r.Entry!.State, r.Entry.RemoteState));

        // 进了台账并落盘；返回的是拷贝
        var saved = new JobLedger(ledger.FilePath).Find(r.Entry.Key);
        Assert.NotNull(saved);
        Assert.Equal(EntryState.Submitted, saved!.State);
        Assert.NotSame(ledger.Find(r.Entry.Key), r.Entry);
    }

    [Fact]
    public async Task SubmitItemReportsWhyNothingWasSubmitted()
    {
        var (engine, _, ledger, svc) = Make(enabled: true);

        var missing = await engine.SubmitItemCoreAsync((_, _) => null, CancellationToken.None);
        Assert.Equal(SubmitItemStatus.NotFound, missing.Status);

        var notNeeded = await engine.SubmitItemCoreAsync((_, _) => ItemEvaluation.Skip("not_needed", "按规则不需要转码"), CancellationToken.None);
        Assert.Equal((SubmitItemStatus.Rejected, "not_needed"), (notNeeded.Status, notNeeded.Code));

        var existing = FailedEntry(ledger);
        var inLedger = await engine.SubmitItemCoreAsync(
            (_, _) => new ItemEvaluation { Verdict = ItemVerdict.InLedger, Code = "already_in_ledger", Message = "台账里已经有这部片", Entry = existing },
            CancellationToken.None);
        Assert.Equal((SubmitItemStatus.InLedger, "already_in_ledger"), (inLedger.Status, inLedger.Code));
        Assert.Equal(existing.Key, inLedger.Entry!.Key);

        Assert.Empty(svc.Submitted);
        Assert.Equal(EntryState.Failed, ledger.Find(existing.Key)!.State);
    }
}
