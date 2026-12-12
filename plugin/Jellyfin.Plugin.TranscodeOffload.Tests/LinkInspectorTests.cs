using Jellyfin.Plugin.TranscodeOffload.Configuration;
using Jellyfin.Plugin.TranscodeOffload.Core;
using Jellyfin.Plugin.TranscodeOffload.Integration;
using Microsoft.Extensions.Logging.Abstractions;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// M-831：原片被降为备用版本（成品当主版本）时，插件要能找到原片、认出已经归组。之前用 12.4 的 FindByPath 找原片，
/// 它会滤掉备用版本，单子永远停在 AwaitingLink、每小时触发一次扫库；对账也把已归组的单子误判成「链接丢了」。
/// </summary>
public sealed class LinkInspectorTests : IDisposable
{
    private static readonly DateTime Now = new(2026, 12, 12, 6, 0, 0, DateTimeKind.Utc);

    private const string Dir = "/media/videostation/Movies/狙击手 (2022)/";
    private const string Source = Dir + "狙击手 (2022).mkv";
    private const string Output = Dir + "狙击手 (2022) - 2160p HEVC SDR.mp4";

    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tow-m831-" + Guid.NewGuid().ToString("N"));

    public void Dispose()
    {
        if (Directory.Exists(_dir))
        {
            Directory.Delete(_dir, true);
        }
    }

    /// <summary>
    /// 假的 Jellyfin 库：一个路径一个（或几个）条目。FindByPath 和生产实现一样能找到备用版本；
    /// VersionPaths 照 12.4 的 GetAllVersions：主版本自己 + 指向它的备用版本（从备用版本问也得到整组）。
    /// </summary>
    private sealed class FakeCatalog : IVersionCatalog
    {
        public List<VersionNode> Items { get; } = new();

        public HashSet<string> Files { get; } = new(StringComparer.Ordinal);

        /// <summary>FindByPath 收到过的路径（用来确认空白路径没有拿去查库）。</summary>
        public List<string> Queried { get; } = new();

        public VersionNode Add(string path, Guid? primary = null)
        {
            var n = new VersionNode { Id = Guid.NewGuid(), Path = path, PrimaryVersionId = primary };
            Items.Add(n);
            Files.Add(path);
            return n;
        }

        public VersionNode? FindByPath(string path, Guid? preferId)
        {
            Queried.Add(path);

            // 照 12.4：Path 为空白时整条路径条件被省略，等于查全库、取最新的任意条目
            var hits = string.IsNullOrWhiteSpace(path) ? Items.ToList() : Items.Where(i => i.Path == path).ToList();
            return hits.FirstOrDefault(i => preferId is Guid p && i.Id == p) ?? hits.LastOrDefault();
        }

        public VersionNode? FindById(Guid id) => Items.FirstOrDefault(i => i.Id == id);

        public IReadOnlyList<string> VersionPaths(Guid id)
        {
            if (FindById(id) is not { } n)
            {
                return Array.Empty<string>();
            }

            var head = n.PrimaryVersionId is Guid p && FindById(p) is { } h ? h : n;
            return new[] { head.Path }.Concat(Items.Where(i => i.PrimaryVersionId == head.Id).Select(i => i.Path)).ToList();
        }

        public bool FileExists(string path) => Files.Contains(path);
    }

    private static LedgerEntry Entry(EntryState state, Guid? sourceItemId = null)
    {
        var e = Build.Entry();
        e.Key = JobLedger.KeyFor(Source, e.Label);
        e.SourcePath = Source;
        e.SourceItemId = sourceItemId?.ToString("N");
        e.Name = "狙击手";
        e.ExpectedOutputPath = Output;
        e.OutputPath = Output;
        e.State = state;
        e.VerifiedUtc = Now.AddHours(-5);
        e.UpdatedUtc = Now.AddHours(-5);
        return e;
    }

    private static LinkFacts Inspect(FakeCatalog c, LedgerEntry e) => new VersionLinker(c).Inspect(e, preferOutputPrimary: true);

    // ------------------------------------------------------------------ 三种成品当主版本 / 原片当备用版本的情况

    [Fact]
    public void OutputPrimaryLinkedByPluginIsGrouped()
    {
        // 流浪地球2：插件按 PreferOutputAsDefault 把成品挂成主版本，原片 PrimaryVersionId 指向成品
        var c = new FakeCatalog();
        var output = c.Add(Output);
        var source = c.Add(Source, primary: output.Id);

        var f = Inspect(c, Entry(EntryState.AwaitingLink, source.Id));

        Assert.True(f.SourceFound);
        Assert.True(f.OutputListedBySource);
        Assert.True(f.DefaultIsOutput);
        Assert.True(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void JellyfinFilenameGroupingWithOutputPrimaryIsGrouped()
    {
        // 狙击手：扫库时 Jellyfin 按文件名把两个文件归成一组，成品当主版本，原片降为备用（台账里记的是原片旧条目 id）
        var c = new FakeCatalog();
        var output = c.Add(Output);
        var source = c.Add(Source, primary: output.Id);

        var f = LinkInspector.Inspect(c, Source, Guid.NewGuid().ToString("N"), Output, true, out var found, out _);

        Assert.Equal(source.Id, found!.Id);
        Assert.False(f.SourceIsAlternateOfOther);
        Assert.True(f.DefaultIsOutput);
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public async Task ReconcileKeepsDoneWhenSourceIsAlternate()
    {
        // 流浪地球 (2019)：已完成、成品当主版本；之前每天 04:00 对账找不到原片，误判「链接丢了」退回 AwaitingLink
        var c = new FakeCatalog();
        var output = c.Add(Output);
        var source = c.Add(Source, primary: output.Id);
        var e = Entry(EntryState.AwaitingLink, source.Id);
        JobStateMachine.ApplyLink(e, LinkDecision.LinkOutputPrimary, Now.AddHours(-1));
        var ledger = Ledger(e);
        using var engine = Engine(c, ledger);

        await engine.ReconcileAsync(CancellationToken.None);

        var saved = new JobLedger(ledger.FilePath).Entries().Single();
        Assert.Equal(EntryState.Done, saved.State);
        Assert.DoesNotContain(saved.Notes, n => n.Contains("链接丢了", StringComparison.Ordinal));
        Assert.Null(saved.ErrorCode);
    }

    [Fact]
    public async Task TrackingFinishesStuckAwaitingLinkWithoutScanning()
    {
        // 线上卡住的 2 单：下一轮跟踪判已归组 → Done，不再算「等索引」。
        // 引擎测试里 _library 是 null：如果还按「等索引」去触发扫库，QueueLibraryScan 会抛 NullReferenceException
        var c = new FakeCatalog();
        var output = c.Add(Output);
        var source = c.Add(Source, primary: output.Id);
        var e = Entry(EntryState.AwaitingLink, source.Id);
        e.Notes.Add("对账发现版本链接丢了，重新挂");
        var ledger = Ledger(e);
        using var engine = Engine(c, ledger);

        await engine.TrackOnceAsync(CancellationToken.None);

        var saved = new JobLedger(ledger.FilePath).Entries().Single();
        Assert.Equal(EntryState.Done, saved.State);
        Assert.Equal("jellyfin", saved.LinkMode);
    }

    // ------------------------------------------------------------------ 没变的行为

    [Fact]
    public void SourcePrimaryGroupStillGrouped()
    {
        // 其余 24 单：原片当主版本、成品是备用版本
        var c = new FakeCatalog();
        var source = c.Add(Source);
        c.Add(Output, primary: source.Id);

        var f = Inspect(c, Entry(EntryState.Done, source.Id));

        Assert.True(VersionLinkPlanner.IsGrouped(f));
        Assert.False(f.DefaultIsOutput);
        Assert.Equal(LinkDecision.GroupedSourceDefault, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public async Task ReconcileStillRelinksWhenLinkReallyLost()
    {
        // 两个文件各是独立条目：真丢了，退回 AwaitingLink 重新挂
        var c = new FakeCatalog();
        var source = c.Add(Source);
        c.Add(Output);
        var e = Entry(EntryState.AwaitingLink, source.Id);
        JobStateMachine.ApplyLink(e, LinkDecision.LinkOutputPrimary, Now.AddHours(-1));
        var ledger = Ledger(e);
        using var engine = Engine(c, ledger);

        await engine.ReconcileAsync(CancellationToken.None);

        var saved = new JobLedger(ledger.FilePath).Entries().Single();
        Assert.Equal(EntryState.AwaitingLink, saved.State);
        Assert.Contains(saved.Notes, n => n.Contains("链接丢了", StringComparison.Ordinal));
        Assert.Equal(LinkDecision.LinkOutputPrimary, VersionLinkPlanner.Decide(Inspect(c, saved)));
    }

    [Fact]
    public void OutputNotIndexedYetStillWaits()
    {
        var c = new FakeCatalog();
        var source = c.Add(Source);

        var f = Inspect(c, Entry(EntryState.AwaitingLink, source.Id));

        Assert.False(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.Wait, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void SourceInAnotherGroupIsStillConflict()
    {
        // 原片是第三个条目的备用版本、成品不在那一组：不自动动
        var c = new FakeCatalog();
        var other = c.Add(Dir + "狙击手 (2022) - 1080p.mkv");
        var source = c.Add(Source, primary: other.Id);
        c.Add(Output);

        Assert.Equal(LinkDecision.Conflict, VersionLinkPlanner.Decide(Inspect(c, Entry(EntryState.AwaitingLink, source.Id))));
    }

    [Fact]
    public void MovedSourceIsMissingAndStaleIdIsIgnored()
    {
        // 原片被移动 / 改名（M-724 批 6）：旧路径没有条目也没有文件 → SourceMissing（行为未改，见 PR 说明）；
        // 台账里的旧 id 指向新路径的条目时不拿来用
        var c = new FakeCatalog();
        var moved = c.Add("/media/videostation/Movies/狙击手 (2022)/新名字.mkv");
        c.Add(Output);

        var f = Inspect(c, Entry(EntryState.Done, moved.Id));

        Assert.False(f.SourceFound);
        Assert.Equal(LinkDecision.SourceMissing, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void LedgerItemIdIsPreferredWhenPathHasSeveralItems()
    {
        // 同一路径有新旧两条（旧的还没清掉）：优先台账里记的那条
        var c = new FakeCatalog();
        var output = c.Add(Output);
        var source = c.Add(Source, primary: output.Id);
        c.Add(Source);

        var f = LinkInspector.Inspect(c, Source, source.Id.ToString("N"), Output, true, out var found, out _);

        Assert.Equal(source.Id, found!.Id);
        Assert.Equal(LinkDecision.AlreadyGrouped, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void PathQueryIncludesAlternateAndOwnedItems()
    {
        // 生产实现的查询：不带这两个开关时 12.4 会滤掉备用版本和归别的条目所有的条目（FindByPath 就是这样）
        var q = LibraryVersionCatalog.PathQuery(Source);
        Assert.Equal(Source, q.Path);
        Assert.False(q.IsFolder);
        Assert.True(q.IncludeOwnedItems);
        Assert.True(q.IncludeAlternateVersions);
        Assert.False(q.GroupByPresentationUniqueKey);
    }

    // ------------------------------------------------------------------ 审查 R1：台账缺成品路径时不查全库、不挂链接

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public void BlankOutputPathNeverQueriesOrLinks(string blank)
    {
        // 原片和一部无关的独立影片都在库里；成品路径为空白。之前会查出全库最新的条目（无关影片）并把它挂成原片的版本
        var c = new FakeCatalog();
        var source = c.Add(Source);
        c.Add("/media/videostation/Movies/无关 (2020)/无关 (2020).mkv");
        var e = Entry(EntryState.AwaitingLink, source.Id);
        e.OutputPath = null;
        e.ExpectedOutputPath = blank;

        var f = Inspect(c, e);

        Assert.DoesNotContain(c.Queried, p => string.IsNullOrWhiteSpace(p));
        Assert.False(f.OutputFound);
        Assert.False(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.Wait, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public void BlankSourcePathNeverQueries()
    {
        var c = new FakeCatalog();
        var output = c.Add(Output);
        c.Add(Source, primary: output.Id);

        var f = LinkInspector.Inspect(c, " ", null, Output, true, out var found, out _);

        Assert.Null(found);
        Assert.DoesNotContain(c.Queried, p => string.IsNullOrWhiteSpace(p));
        Assert.False(VersionLinkPlanner.IsGrouped(f));
        Assert.Equal(LinkDecision.SourceMissing, VersionLinkPlanner.Decide(f));
    }

    [Fact]
    public async Task TrackingBlankOutputPathStaysWaitingWithoutLinkOrScan()
    {
        // 跟踪：不挂链接（_library 是 null，真去挂会出异常被吞掉，但单子不会变 Done），也不为它触发扫库（会抛 NullReferenceException）
        var c = new FakeCatalog();
        var source = c.Add(Source);
        c.Add("/media/videostation/Movies/无关 (2020)/无关 (2020).mkv");
        var e = Entry(EntryState.AwaitingLink, source.Id);
        e.OutputPath = null;
        e.ExpectedOutputPath = string.Empty;
        var ledger = Ledger(e);
        using var engine = Engine(c, ledger);

        await engine.TrackOnceAsync(CancellationToken.None);

        var saved = new JobLedger(ledger.FilePath).Entries().Single();
        Assert.Equal(EntryState.AwaitingLink, saved.State);
        Assert.Null(saved.Link);
        Assert.DoesNotContain(c.Queried, p => string.IsNullOrWhiteSpace(p));
    }

    [Fact]
    public void ProductionCatalogRejectsBlankPaths()
    {
        // 生产实现：空白路径不碰 ILibraryManager（这里传 null，碰了就抛异常），查询构造直接拒绝
        var catalog = new LibraryVersionCatalog(null!);
        Assert.Null(catalog.FindByPath(string.Empty, null));
        Assert.Null(catalog.FindByPath("  ", Guid.NewGuid()));
        Assert.Throws<ArgumentException>(() => LibraryVersionCatalog.PathQuery(string.Empty));
    }

    private JobLedger Ledger(LedgerEntry e)
    {
        var ledger = new JobLedger(Path.Combine(_dir, "ledger.json"));
        ledger.Upsert(e);
        ledger.Save();
        return ledger;
    }

    private static OffloadEngine Engine(FakeCatalog c, JobLedger ledger)
    {
        var cfg = new PluginConfiguration { Enabled = true, PreferOutputAsDefault = true, ScanCooldownMinutes = 60 };
        return new OffloadEngine(null!, null!, null!, new VersionLinker(c), NullLogger<OffloadEngine>.Instance, () => cfg, ledger, () => new NoService());
    }

    private sealed class NoService : ITranscodeService
    {
        public Task<Capabilities> GetCapabilitiesAsync(CancellationToken ct) => throw new InvalidOperationException();

        public Task<RemoteJob> SubmitAsync(JobRequest request, CancellationToken ct) => throw new InvalidOperationException();

        public Task<RemoteJob?> GetJobAsync(string id, CancellationToken ct) => throw new InvalidOperationException();

        public Task<RemoteJob?> CancelJobAsync(string id, CancellationToken ct) => throw new InvalidOperationException();
    }
}
