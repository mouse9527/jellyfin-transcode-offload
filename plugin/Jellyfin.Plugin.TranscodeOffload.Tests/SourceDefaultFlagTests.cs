using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Core;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using Microsoft.Extensions.Logging.Abstractions;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// M-811：播放时自动选版本（M-776）开着时，<c>default_is_source</c> 不算待人工：已有的标记在下一轮跟踪 / 对账时清掉，
/// 完成单上的说明改成「不用手动选」；开关关掉后按原来的口径重新列进待人工。别的原因的标记不动。
/// </summary>
public sealed class SourceDefaultFlagTests : IDisposable
{
    private static readonly DateTime Now = new(2026, 12, 11, 10, 0, 0, DateTimeKind.Utc);

    private const string BreakingBad1 = "/media/videostation/TV/绝命毒师/Season 4/绝命毒师 S04E01.mkv";
    private const string BreakingBad2 = "/media/videostation/TV/绝命毒师/Season 4/绝命毒师 S04E02.mkv";
    private const string Broken = "/media/videostation/Anime/坏文件 S01E01.mkv";
    private const string Conflict = "/media/videostation/Movies/冲突 (2020)/冲突 (2020).mkv";

    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tow-srcdef-" + Guid.NewGuid().ToString("N"));

    public void Dispose()
    {
        if (Directory.Exists(_dir))
        {
            Directory.Delete(_dir, true);
        }
    }

    private static LedgerEntry SourceDefaultDone(string path)
    {
        var e = Build.Entry();
        e.Key = JobLedger.KeyFor(path, e.Label);
        e.SourcePath = path;
        e.State = EntryState.AwaitingLink;
        JobStateMachine.ApplyLink(e, LinkDecision.GroupedSourceDefault, Now);
        return e;
    }

    /// <summary>M-776 上线前的台账：两集 default_is_source（带旧说明和标记），外加坏文件和归组冲突两条别的标记。</summary>
    private JobLedger OldLedger()
    {
        var ledger = new JobLedger(Path.Combine(_dir, "ledger.json"));
        foreach (var p in new[] { BreakingBad1, BreakingBad2 })
        {
            ledger.Upsert(SourceDefaultDone(p));
            ledger.SetFlag(p, "default_is_source", new[] { "GRAPHIC_SUBS_ONLY" }, Now);
        }

        ledger.SetFlag(Broken, "no_stream_info", Array.Empty<string>(), Now);
        ledger.SetFlag(Conflict, "link_conflict", Array.Empty<string>(), Now);
        return ledger;
    }

    private static List<string> Reasons(JobLedger ledger) => ledger.Snapshot().Flags.Select(f => f.Reason).OrderBy(r => r, StringComparer.Ordinal).ToList();

    [Fact]
    public void AutoSelectOnClearsOnlySourceDefaultFlagsAndRewordsTheHint()
    {
        var ledger = OldLedger();
        Assert.Equal(4, ledger.Snapshot().Flags.Count);

        Assert.True(JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: true, Now) > 0);

        Assert.Equal(new[] { "link_conflict", "no_stream_info" }, Reasons(ledger));
        foreach (var e in ledger.Entries())
        {
            // 状态、错误码不变（判定规则不改），只换说明、记一条备注
            Assert.Equal((EntryState.Done, "default_is_source"), (e.State, e.ErrorCode));
            Assert.Equal(JobStateMachine.SourceDefaultAutoSelectHint, e.ErrorMessage);
            Assert.Contains(e.Notes, n => n.Contains("不再算待人工", StringComparison.Ordinal));
        }

        // 再跑一轮不重复改、不重复记备注
        Assert.Equal(0, JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: true, Now));
        Assert.All(ledger.Entries(), e => Assert.Single(e.Notes));
    }

    [Fact]
    public void AutoSelectOffRestoresTheFlagsAndTheManualPickHint()
    {
        var ledger = OldLedger();
        JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: true, Now);

        Assert.True(JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: false, Now) > 0);

        Assert.Equal(new[] { "default_is_source", "default_is_source", "link_conflict", "no_stream_info" }, Reasons(ledger));
        Assert.All(ledger.Entries(), e => Assert.Equal(JobStateMachine.SourceDefaultHint, e.ErrorMessage));
        Assert.Equal(0, JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: false, Now));
    }

    [Fact]
    public void AutoSelectOffLeavesAnExistingFlagOfAnotherReasonAlone()
    {
        var ledger = new JobLedger(Path.Combine(_dir, "ledger.json"));
        ledger.Upsert(SourceDefaultDone(Conflict));
        ledger.SetFlag(Conflict, "link_conflict", Array.Empty<string>(), Now);

        Assert.Equal(0, JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: false, Now));
        Assert.Equal(new[] { "link_conflict" }, Reasons(ledger));
    }

    [Fact]
    public void OnlyDoneSourceDefaultEntriesAreTouched()
    {
        var ledger = new JobLedger(Path.Combine(_dir, "ledger.json"));
        var running = Build.Entry();
        running.ErrorCode = "default_is_source"; // 不该出现，但即便有也不是完成单，不动
        running.ErrorMessage = "x";
        ledger.Upsert(running);

        Assert.Equal(0, JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: false, Now));
        Assert.Equal(0, JobStateMachine.SyncSourceDefaultFlags(ledger, autoSelect: true, Now));
        Assert.Equal("x", ledger.Find(running.Key)!.ErrorMessage);
        Assert.Empty(ledger.Snapshot().Flags);
    }

    [Theory]
    [InlineData(false, false, false, false)]
    [InlineData(true, false, false, false)] // 只开总开关、两个子开关都关：自动选版本不生效，仍算待人工
    [InlineData(false, true, true, false)]  // 子开关开、总开关关：不生效
    [InlineData(true, true, false, true)]
    [InlineData(true, false, true, true)]
    [InlineData(true, true, true, true)]
    public async Task TrackingPassFollowsTheSwitches(bool master, bool server, bool web, bool cleared)
    {
        var ledger = OldLedger();
        var cfg = new PluginConfiguration
        {
            Enabled = true,
            PreferDirectPlayVersion = master,
            PreferDirectPlayServerReorder = server,
            PreferDirectPlayWebScript = web,
        };
        Assert.Equal(cleared, DirectPlaySwitches.AnyActive(cfg));
        using var engine = new OffloadEngine(null!, null!, null!, null!, NullLogger<OffloadEngine>.Instance, () => cfg, ledger, () => new NoService());

        await engine.TrackOnceAsync(CancellationToken.None);

        // 下一轮跟踪就生效，并且落盘（页面读的是台账）
        var saved = new JobLedger(ledger.FilePath);
        var expected = cleared
            ? new[] { "link_conflict", "no_stream_info" }
            : new[] { "default_is_source", "default_is_source", "link_conflict", "no_stream_info" };
        Assert.Equal(expected, Reasons(saved));
        Assert.All(saved.Entries(), e => Assert.Equal(cleared ? JobStateMachine.SourceDefaultAutoSelectHint : JobStateMachine.SourceDefaultHint, e.ErrorMessage));
    }

    /// <summary>跟踪时用不到转码服务（台账里只有完成单）。</summary>
    private sealed class NoService : ITranscodeService
    {
        public Task<Capabilities> GetCapabilitiesAsync(CancellationToken ct) => throw new InvalidOperationException();

        public Task<RemoteJob> SubmitAsync(JobRequest request, CancellationToken ct) => throw new InvalidOperationException();

        public Task<RemoteJob?> GetJobAsync(string id, CancellationToken ct) => throw new InvalidOperationException();

        public Task<RemoteJob?> CancelJobAsync(string id, CancellationToken ct) => throw new InvalidOperationException();
    }
}
