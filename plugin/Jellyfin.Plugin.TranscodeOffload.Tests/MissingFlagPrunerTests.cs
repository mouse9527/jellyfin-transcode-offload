using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// M-816：文件删掉、Jellyfin 扫库移除条目后，「待人工」标记在下一轮扫描后清掉；NAS 挂载读不到时不能误清。
/// 文件系统用假的 fileExists 代替（只认 <see cref="_files"/> 里的路径）。
/// </summary>
public sealed class MissingFlagPrunerTests : IDisposable
{
    private static readonly DateTime Now = new(2026, 12, 11, 10, 0, 0, DateTimeKind.Utc);

    private const string Root = "/media/videostation";
    private const string Jojo = Root + "/Anime/JOJO的奇妙冒险 (2012) [tmdbid-45790]/Season 02";
    private const string Hjh = Root + "/Anime/画江湖之杯莫停";
    private const string Movies = Root + "/Movies";

    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tow-prune-" + Guid.NewGuid().ToString("N"));

    /// <summary>当前「读得到」的文件。</summary>
    private readonly HashSet<string> _files = new(StringComparer.Ordinal);

    public void Dispose()
    {
        if (Directory.Exists(_dir))
        {
            Directory.Delete(_dir, true);
        }
    }

    private bool Exists(string p) => _files.Contains(p);

    private JobLedger NewLedger() => new(Path.Combine(_dir, "ledger.json"));

    private static string Ep(string dir, string name, int s, int e) => $"{dir}/{name} S{s:00}E{e:00}.mkv";

    private static List<string> Paths(JobLedger ledger) => ledger.Snapshot().Flags.Select(f => f.Path).OrderBy(p => p, StringComparer.Ordinal).ToList();

    /// <summary>
    /// 复现 M-813 删完后的样子：25 条 no_stream_info，其中 10 个（文件头为零）已删、Jellyfin 条目已移除；
    /// 15 个 0 字节文件还在、Jellyfin 条目也还在。另外一条别的原因的标记在一部正常的片子上。
    /// 下一轮扫描后只清那 10 条。
    /// </summary>
    [Fact]
    public void ClearsOnlyFlagsWhoseFileAndLibraryItemAreGone()
    {
        var ledger = NewLedger();
        var library = new List<string>();

        var deleted = new[] { 8, 15, 16, 17, 18, 23, 24 }.Select(e => Ep(Jojo, "JOJO", 2, e))
            .Concat(new[] { 25, 33, 40 }.Select(e => Ep(Hjh, "画江湖之杯莫停", 1, e)))
            .ToList();
        var zeroByte = Enumerable.Range(1, 15).Select(e => Ep(Hjh, "画江湖之杯莫停", 1, e)).ToList();
        foreach (var p in deleted.Concat(zeroByte))
        {
            ledger.SetFlag(p, "no_stream_info", Array.Empty<string>(), Now);
        }

        // 0 字节文件还在（文件在、Jellyfin 条目在）
        foreach (var p in zeroByte)
        {
            _files.Add(p);
            library.Add(p);
        }

        // 同一季没删的集，读得到
        foreach (var e in new[] { 1, 2, 3 })
        {
            _files.Add(Ep(Jojo, "JOJO", 2, e));
            library.Add(Ep(Jojo, "JOJO", 2, e));
        }

        var conflict = Movies + "/冲突 (2020)/冲突 (2020).mkv";
        _files.Add(conflict);
        library.Add(conflict);
        ledger.SetFlag(conflict, "link_conflict", Array.Empty<string>(), Now);

        var removed = MissingFlagPruner.Prune(ledger, library, new[] { Root }, Exists);

        Assert.Equal(deleted.OrderBy(p => p, StringComparer.Ordinal), removed.Select(f => f.Path).OrderBy(p => p, StringComparer.Ordinal));
        Assert.All(removed, f => Assert.Equal("no_stream_info", f.Reason));
        Assert.Equal(zeroByte.Append(conflict).OrderBy(p => p, StringComparer.Ordinal), Paths(ledger));
    }

    /// <summary>15 个 0 字节文件之后被删、Jellyfin 扫库移除条目：再下一轮扫描也会清掉。</summary>
    [Fact]
    public void ZeroByteFilesAreClearedOnceDeletedAndRemovedFromLibrary()
    {
        var ledger = NewLedger();
        var zeroByte = Enumerable.Range(1, 15).Select(e => Ep(Hjh, "画江湖之杯莫停", 1, e)).ToList();
        foreach (var p in zeroByte)
        {
            ledger.SetFlag(p, "no_stream_info", Array.Empty<string>(), Now);
        }

        var survivor = Ep(Hjh, "画江湖之杯莫停", 1, 30);
        _files.Add(survivor);

        var removed = MissingFlagPruner.Prune(ledger, new[] { survivor }, new[] { Root }, Exists);

        Assert.Equal(15, removed.Count);
        Assert.Empty(ledger.Snapshot().Flags);
    }

    /// <summary>NAS 挂载断了：所有文件都读不到，Jellyfin 条目暂时还在或已不在都不清。</summary>
    [Fact]
    public void MountDownKeepsEverything()
    {
        var ledger = NewLedger();
        var gone = Ep(Jojo, "JOJO", 2, 8);
        ledger.SetFlag(gone, "no_stream_info", Array.Empty<string>(), Now);
        var library = new[] { Ep(Jojo, "JOJO", 2, 1), Ep(Jojo, "JOJO", 2, 2), Movies + "/Foo (2020)/Foo (2020).mkv" };

        // _files 为空：什么都读不到
        var removed = MissingFlagPruner.Prune(ledger, library, new[] { Root }, Exists);

        Assert.Empty(removed);
        Assert.Equal(new[] { gone }, Paths(ledger));
        Assert.Equal(MissingFlagDecision.MountUnverified, MissingFlagPruner.Decide(gone, new HashSet<string>(library), new[] { Root }, Exists));
    }

    /// <summary>离它最近的邻居（同一季）都读不到，即使片库别处能读到也不清：只认最近的那一级。</summary>
    [Fact]
    public void NearestSiblingsUnreadableKeepsFlagEvenIfOtherDirsReadable()
    {
        var gone = Ep(Jojo, "JOJO", 2, 8);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        var elsewhere = Movies + "/Foo (2020)/Foo (2020).mkv";
        _files.Add(elsewhere);
        var library = new HashSet<string>(StringComparer.Ordinal) { sibling, elsewhere };

        Assert.Equal(MissingFlagDecision.MountUnverified, MissingFlagPruner.Decide(gone, library, new[] { Root }, Exists));

        _files.Add(sibling);
        Assert.Equal(MissingFlagDecision.Remove, MissingFlagPruner.Decide(gone, library, new[] { Root }, Exists));
    }

    /// <summary>整部片的文件夹都删了：往上找到片库里别的片子，读得到就清。</summary>
    [Fact]
    public void WholeFolderDeletedUsesHigherLevelWitness()
    {
        var gone = Movies + "/坏片 (2001)/坏片 (2001).mkv";
        var other = Movies + "/Foo (2020)/Foo (2020).mkv";
        _files.Add(other);
        var library = new HashSet<string>(StringComparer.Ordinal) { other };

        Assert.Equal(MissingFlagDecision.Remove, MissingFlagPruner.Decide(gone, library, new[] { Root }, Exists));
    }

    [Fact]
    public void StillInLibraryOrFileStillThereIsKept()
    {
        var p = Ep(Jojo, "JOJO", 2, 8);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        _files.Add(sibling);

        // Jellyfin 还有这个条目（文件暂时读不到也一样，等 Jellyfin 自己扫库移除）
        Assert.Equal(MissingFlagDecision.StillInLibrary,
            MissingFlagPruner.Decide(p, new HashSet<string>(StringComparer.Ordinal) { p, sibling }, new[] { Root }, Exists));

        // Jellyfin 暂时没有这个条目，但文件还在
        _files.Add(p);
        Assert.Equal(MissingFlagDecision.FileStillExists,
            MissingFlagPruner.Decide(p, new HashSet<string>(StringComparer.Ordinal) { sibling }, new[] { Root }, Exists));
    }

    /// <summary>不在任何片库根目录下、或片库根目录下没有别的条目：判断不了挂载，不清。</summary>
    [Fact]
    public void OutsideRootsOrNoWitnessIsKept()
    {
        var other = Movies + "/Foo (2020)/Foo (2020).mkv";
        _files.Add(other);
        var library = new HashSet<string>(StringComparer.Ordinal) { other };

        Assert.Equal(MissingFlagDecision.OutsideLibraryRoots,
            MissingFlagPruner.Decide("/mnt/other/x.mkv", library, new[] { Root }, Exists));

        // 另一个片库根目录下只有这一个（已删的）路径，没有别的条目作证
        Assert.Equal(MissingFlagDecision.MountUnverified,
            MissingFlagPruner.Decide("/media/video/Lonely (2000)/Lonely (2000).mkv", library, new[] { Root, "/media/video" }, Exists));
    }

    /// <summary>根目录结尾带 '/' 照样认；"/" 不算片库根目录（不能拿整个文件系统作证）。</summary>
    [Fact]
    public void RootsAreNormalizedAndSlashIsIgnored()
    {
        var ledger = NewLedger();
        var gone = Ep(Jojo, "JOJO", 2, 8);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        _files.Add(sibling);
        ledger.SetFlag(gone, "no_stream_info", Array.Empty<string>(), Now);

        Assert.Empty(MissingFlagPruner.Prune(ledger, new[] { sibling }, new[] { "/" }, Exists));
        Assert.Single(ledger.Snapshot().Flags);

        Assert.Single(MissingFlagPruner.Prune(ledger, new[] { sibling }, new[] { Root + "/" }, Exists));
        Assert.Empty(ledger.Snapshot().Flags);
    }

    /// <summary>Jellyfin 这一轮一个条目都没返回、或者没有片库根目录：媒体库异常，什么都不清。</summary>
    [Fact]
    public void EmptyLibraryOrNoRootsDoesNothing()
    {
        var ledger = NewLedger();
        var gone = Ep(Jojo, "JOJO", 2, 8);
        ledger.SetFlag(gone, "no_stream_info", Array.Empty<string>(), Now);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        _files.Add(sibling);

        Assert.Empty(MissingFlagPruner.Prune(ledger, Array.Empty<string>(), new[] { Root }, Exists));
        Assert.Empty(MissingFlagPruner.Prune(ledger, new[] { sibling }, Array.Empty<string>(), Exists));
        Assert.Single(ledger.Snapshot().Flags);
    }

    /// <summary>只清标记，不动台账里的任务行。</summary>
    [Fact]
    public void LedgerEntriesAreNotTouched()
    {
        var ledger = NewLedger();
        var gone = Ep(Jojo, "JOJO", 2, 8);
        var e = Build.Entry();
        e.SourcePath = gone;
        e.State = EntryState.Done;
        ledger.Upsert(e);
        ledger.SetFlag(gone, "default_is_source", Array.Empty<string>(), Now);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        _files.Add(sibling);

        Assert.Single(MissingFlagPruner.Prune(ledger, new[] { sibling }, new[] { Root }, Exists));
        var snap = ledger.Snapshot();
        Assert.Empty(snap.Flags);
        Assert.Single(snap.Entries);
        Assert.Equal(EntryState.Done, snap.Entries[0].State);
    }
}
