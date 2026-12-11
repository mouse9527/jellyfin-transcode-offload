using Jellyfin.Plugin.TranscodeOffload.Core;

namespace Jellyfin.Plugin.TranscodeOffload.Tests;

/// <summary>
/// M-816：文件删掉、Jellyfin 扫库移除条目后，「待人工」标记在下一轮扫描后清掉；NAS 挂载断了、某一级目录读不了时不能误清。
/// 文件系统用 <see cref="FakeFs"/> 代替：能区分「明确不存在」和「读不了」。
/// </summary>
public sealed class MissingFlagPrunerTests : IDisposable
{
    private static readonly DateTime Now = new(2026, 12, 11, 10, 0, 0, DateTimeKind.Utc);

    private const string Root = "/media/videostation";
    private const string Anime = Root + "/Anime";
    private const string JojoShow = Anime + "/JOJO的奇妙冒险 (2012) [tmdbid-45790]";
    private const string Jojo = JojoShow + "/Season 02";
    private const string Jojo1 = JojoShow + "/Season 01";
    private const string Hjh = Anime + "/画江湖之杯莫停";
    private const string Movies = Root + "/Movies";

    private readonly string _dir = Path.Combine(Path.GetTempPath(), "tow-prune-" + Guid.NewGuid().ToString("N"));
    private readonly FakeFs _fs = new();

    public void Dispose()
    {
        if (Directory.Exists(_dir))
        {
            Directory.Delete(_dir, true);
        }
    }

    /// <summary>
    /// 假文件系统：<see cref="Files"/> 里的文件存在，它们的各级上级目录和 <see cref="EmptyDirs"/> 里的目录存在；
    /// <see cref="Unreadable"/> 里的路径及其下面的一切查起来都是「读不了」（模拟 NFS I/O 错误、超时、没权限）。
    /// </summary>
    private sealed class FakeFs : IFileProbe
    {
        public HashSet<string> Files { get; } = new(StringComparer.Ordinal);

        public HashSet<string> EmptyDirs { get; } = new(StringComparer.Ordinal);

        public HashSet<string> Unreadable { get; } = new(StringComparer.Ordinal);

        public List<string> Listed { get; } = new();

        public PathState Stat(string path)
        {
            if (IsUnreadable(path))
            {
                return PathState.Unknown;
            }

            return Files.Contains(path) || Dirs().Contains(path) ? PathState.Exists : PathState.Missing;
        }

        public DirListing List(string dir)
        {
            Listed.Add(dir);
            if (IsUnreadable(dir))
            {
                return new DirListing { State = PathState.Unknown };
            }

            var dirs = Dirs();
            if (!dirs.Contains(dir))
            {
                return new DirListing { State = PathState.Missing };
            }

            var names = Files.Concat(dirs)
                .Where(p => p.StartsWith(dir + "/", StringComparison.Ordinal) && p.IndexOf('/', dir.Length + 1) < 0)
                .Select(p => p[(dir.Length + 1)..])
                .ToHashSet(StringComparer.Ordinal);
            return new DirListing { State = PathState.Exists, Names = names };
        }

        private bool IsUnreadable(string path)
            => Unreadable.Any(u => path == u || path.StartsWith(u + "/", StringComparison.Ordinal));

        private HashSet<string> Dirs()
        {
            var dirs = new HashSet<string>(EmptyDirs, StringComparer.Ordinal);
            foreach (var f in Files)
            {
                for (var i = f.LastIndexOf('/'); i > 0; i = f.LastIndexOf('/', i - 1))
                {
                    dirs.Add(f[..i]);
                }
            }

            return dirs;
        }
    }

    /// <summary>直接给结果的探测器（用来造「前后矛盾」）。</summary>
    private sealed class FixedProbe : IFileProbe
    {
        public Func<string, PathState> StatFn { get; init; } = _ => PathState.Missing;

        public Func<string, DirListing> ListFn { get; init; } = _ => new DirListing { State = PathState.Missing };

        public PathState Stat(string path) => StatFn(path);

        public DirListing List(string dir) => ListFn(dir);
    }

    private JobLedger NewLedger() => new(Path.Combine(_dir, "ledger.json"));

    private static string Ep(string dir, string name, int s, int e) => $"{dir}/{name} S{s:00}E{e:00}.mkv";

    private static HashSet<string> Set(params string[] paths) => new(paths, StringComparer.Ordinal);

    private static List<string> Paths(JobLedger ledger) => ledger.Snapshot().Flags.Select(f => f.Path).OrderBy(p => p, StringComparer.Ordinal).ToList();

    private MissingFlagDecision Decide(string path, ISet<string> library, params string[] roots)
        => MissingFlagPruner.Decide(path, library, roots.Length == 0 ? new[] { Root } : roots, _fs);

    /// <summary>
    /// 复现 M-813 删完后的样子：25 条 no_stream_info，其中 10 个（文件头为零）已删、Jellyfin 条目已移除，同目录的字幕还在；
    /// 15 个 0 字节文件还在、Jellyfin 条目也还在。另外一条别的原因的标记在一部正常的片子上。下一轮扫描后只清那 10 条。
    /// </summary>
    [Fact]
    public void ClearsOnlyFlagsWhoseFileAndLibraryItemAreGone()
    {
        var ledger = NewLedger();
        var library = new List<string>();

        var jojoDeleted = new[] { 8, 15, 16, 17, 18, 23, 24 }.Select(e => Ep(Jojo, "JOJO", 2, e)).ToList();
        var deleted = jojoDeleted.Concat(new[] { 25, 33, 40 }.Select(e => Ep(Hjh, "画江湖之杯莫停", 1, e))).ToList();
        var zeroByte = Enumerable.Range(1, 15).Select(e => Ep(Hjh, "画江湖之杯莫停", 1, e)).ToList();
        foreach (var p in deleted.Concat(zeroByte))
        {
            ledger.SetFlag(p, "no_stream_info", Array.Empty<string>(), Now);
        }

        foreach (var p in zeroByte)
        {
            _fs.Files.Add(p);
            library.Add(p);
        }

        // 删掉的集同目录的字幕都还在
        foreach (var p in jojoDeleted)
        {
            _fs.Files.Add(p[..^4] + ".chs.ass");
        }

        var conflict = Movies + "/冲突 (2020)/冲突 (2020).mkv";
        _fs.Files.Add(conflict);
        library.Add(conflict);
        ledger.SetFlag(conflict, "link_conflict", Array.Empty<string>(), Now);

        var removed = MissingFlagPruner.Prune(ledger, library, new[] { Root }, _fs);

        Assert.Equal(deleted.OrderBy(p => p, StringComparer.Ordinal), removed.Select(f => f.Path).OrderBy(p => p, StringComparer.Ordinal));
        Assert.All(removed, f => Assert.Equal("no_stream_info", f.Reason));
        Assert.Equal(zeroByte.Append(conflict).OrderBy(p => p, StringComparer.Ordinal), Paths(ledger));

        // 同一目录一轮只列一次
        Assert.Equal(_fs.Listed.Count, _fs.Listed.Distinct(StringComparer.Ordinal).Count());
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
        _fs.Files.Add(survivor);

        var removed = MissingFlagPruner.Prune(ledger, new[] { survivor }, new[] { Root }, _fs);

        Assert.Equal(15, removed.Count);
        Assert.Empty(ledger.Snapshot().Flags);
    }

    /// <summary>NAS 没挂上：挂载点是空目录，或者连挂载点都没有，都不清。</summary>
    [Fact]
    public void MountDownKeepsEverything()
    {
        var gone = Ep(Jojo, "JOJO", 2, 8);
        var library = Set(Ep(Jojo, "JOJO", 2, 1));

        _fs.EmptyDirs.Add(Root);
        Assert.Equal(MissingFlagDecision.MountUnverified, Decide(gone, library));

        _fs.EmptyDirs.Clear();
        Assert.Equal(MissingFlagDecision.MountUnverified, Decide(gone, library));

        var ledger = NewLedger();
        ledger.SetFlag(gone, "no_stream_info", Array.Empty<string>(), Now);
        Assert.Empty(MissingFlagPruner.Prune(ledger, library, new[] { Root }, _fs));
        Assert.Equal(new[] { gone }, Paths(ledger));
    }

    /// <summary>
    /// 审查 R1 第 1 项：这一季目录暂时读不了（Jellyfin 扫库时也读不到，移除了这一季的条目），同剧另一季还读得到。
    /// 不能拿另一季作证，不清。文件本身查起来读不了（I/O 错误）也不清。
    /// </summary>
    [Fact]
    public void UnreadableDirectoryIsNotTreatedAsDeletedEvenIfSiblingSeasonReadable()
    {
        var gone = Ep(Jojo, "JOJO", 2, 8);
        _fs.Files.Add(gone);
        _fs.Files.Add(Ep(Jojo, "JOJO", 2, 1));
        _fs.Files.Add(Ep(Jojo1, "JOJO", 1, 1));
        var library = Set(Ep(Jojo1, "JOJO", 1, 1)); // 第二季的条目都被 Jellyfin 移除了

        _fs.Unreadable.Add(Jojo);
        Assert.Equal(MissingFlagDecision.AccessError, Decide(gone, library));

        // 文件本身读不了（目录能列）
        _fs.Unreadable.Clear();
        _fs.Unreadable.Add(gone);
        Assert.Equal(MissingFlagDecision.AccessError, Decide(gone, library));

        // 文件明确不存在，但上一级（整季文件夹已不存在）再往上那一级读不了
        _fs.Unreadable.Clear();
        _fs.Files.RemoveWhere(p => p.StartsWith(Jojo + "/", StringComparison.Ordinal));
        _fs.Unreadable.Add(JojoShow);
        Assert.Equal(MissingFlagDecision.AccessError, Decide(gone, library));

        // 读得到了：同剧那一级列出来没有第二季，才算整季删了
        _fs.Unreadable.Clear();
        Assert.Equal(MissingFlagDecision.Remove, Decide(gone, library));
    }

    /// <summary>
    /// 审查 R1 第 2 项：同目录里 Jellyfin 还没清走的旧条目排在前面（文件都已不在），后面才有读得到的文件。
    /// 判断只看目录列表，不依赖 Jellyfin 条目顺序或数量，照样清。
    /// </summary>
    [Fact]
    public void StaleLibraryNeighboursDoNotBlockClearing()
    {
        var gone = Ep(Jojo, "JOJO", 2, 8);
        var stale = new[] { 1, 2, 3 }.Select(e => Ep(Jojo, "JOJO", 2, e)).ToArray();
        var fourth = Ep(Jojo, "JOJO", 2, 4);
        _fs.Files.Add(fourth);
        var library = Set(stale.Append(fourth).ToArray());

        Assert.Equal(MissingFlagDecision.Remove, Decide(gone, library));

        // 那几条旧条目自己的标记：Jellyfin 还列着，不在这里清，等 Jellyfin 扫库移除后再说
        Assert.Equal(MissingFlagDecision.StillInLibrary, Decide(stale[0], library));
    }

    /// <summary>整部片的文件夹删了：上一级明确不存在，往上到 Movies 读得到、列表里没有这个文件夹，清。整部剧（含季文件夹）删了同理。</summary>
    [Fact]
    public void WholeFolderDeletedIsCleared()
    {
        _fs.Files.Add(Movies + "/Foo (2020)/Foo (2020).mkv");
        _fs.Files.Add(Hjh + "/画江湖之杯莫停 S01E01.mkv");
        var library = Set(Movies + "/Foo (2020)/Foo (2020).mkv");

        Assert.Equal(MissingFlagDecision.Remove, Decide(Movies + "/坏片 (2001)/坏片 (2001).mkv", library));
        Assert.Equal(MissingFlagDecision.Remove, Decide(Ep(Jojo, "JOJO", 2, 8), library));
    }

    /// <summary>最后一集删了、季文件夹留成空目录：空目录不算证据（和没挂上的挂载点分不开），不清；文件夹删掉后再清。</summary>
    [Fact]
    public void EmptyDirectoryIsNotEvidence()
    {
        var gone = Ep(Jojo, "JOJO", 2, 8);
        _fs.EmptyDirs.Add(Jojo);
        _fs.Files.Add(Ep(Jojo1, "JOJO", 1, 1));
        var library = Set(Ep(Jojo1, "JOJO", 1, 1));

        Assert.Equal(MissingFlagDecision.MountUnverified, Decide(gone, library));

        _fs.EmptyDirs.Clear();
        Assert.Equal(MissingFlagDecision.Remove, Decide(gone, library));
    }

    [Fact]
    public void StillInLibraryOrFileStillThereIsKept()
    {
        var p = Ep(Jojo, "JOJO", 2, 8);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        _fs.Files.Add(sibling);

        // Jellyfin 还有这个条目（文件已经不在也一样，等 Jellyfin 自己扫库移除）
        Assert.Equal(MissingFlagDecision.StillInLibrary, Decide(p, Set(p, sibling)));

        // Jellyfin 暂时没有这个条目，但文件还在
        _fs.Files.Add(p);
        Assert.Equal(MissingFlagDecision.FileStillExists, Decide(p, Set(sibling)));
    }

    /// <summary>目录列表里还有这个文件、查文件却说不存在：前后矛盾，不清。</summary>
    [Fact]
    public void InconsistentProbeIsKept()
    {
        var p = Ep(Jojo, "JOJO", 2, 8);
        var probe = new FixedProbe
        {
            StatFn = _ => PathState.Missing,
            ListFn = d => new DirListing { State = PathState.Exists, Names = new HashSet<string>(StringComparer.Ordinal) { Path.GetFileName(p), "other.mkv" } },
        };

        Assert.Equal(MissingFlagDecision.AccessError, MissingFlagPruner.Decide(p, Set("/x"), new[] { Root }, probe));
    }

    /// <summary>不在任何片库根目录下、或片库根目录本身不存在：不清。</summary>
    [Fact]
    public void OutsideRootsOrMissingRootIsKept()
    {
        _fs.Files.Add(Movies + "/Foo (2020)/Foo (2020).mkv");
        var library = Set(Movies + "/Foo (2020)/Foo (2020).mkv");

        Assert.Equal(MissingFlagDecision.OutsideLibraryRoots, Decide("/mnt/other/x.mkv", library));
        Assert.Equal(MissingFlagDecision.MountUnverified, Decide("/media/video/Lonely (2000)/Lonely (2000).mkv", library, Root, "/media/video"));
    }

    /// <summary>根目录结尾带 '/' 照样认；"/" 不算片库根目录（不能拿整个文件系统作证）。</summary>
    [Fact]
    public void RootsAreNormalizedAndSlashIsIgnored()
    {
        var ledger = NewLedger();
        var gone = Ep(Jojo, "JOJO", 2, 8);
        var sibling = Ep(Jojo, "JOJO", 2, 1);
        _fs.Files.Add(sibling);
        ledger.SetFlag(gone, "no_stream_info", Array.Empty<string>(), Now);

        Assert.Empty(MissingFlagPruner.Prune(ledger, new[] { sibling }, new[] { "/" }, _fs));
        Assert.Single(ledger.Snapshot().Flags);

        Assert.Single(MissingFlagPruner.Prune(ledger, new[] { sibling }, new[] { Root + "/" }, _fs));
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
        _fs.Files.Add(sibling);

        Assert.Empty(MissingFlagPruner.Prune(ledger, Array.Empty<string>(), new[] { Root }, _fs));
        Assert.Empty(MissingFlagPruner.Prune(ledger, new[] { sibling }, Array.Empty<string>(), _fs));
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
        _fs.Files.Add(sibling);

        Assert.Single(MissingFlagPruner.Prune(ledger, new[] { sibling }, new[] { Root }, _fs));
        var snap = ledger.Snapshot();
        Assert.Empty(snap.Flags);
        Assert.Single(snap.Entries);
        Assert.Equal(EntryState.Done, snap.Entries[0].State);
    }

    /// <summary>真实文件系统：删掉的文件算「明确不存在」，目录列表能列出来（在临时目录上跑）。</summary>
    [Fact]
    public void FileSystemProbeDistinguishesMissing()
    {
        var season = Path.Combine(_dir, "lib", "Show", "Season 01");
        Directory.CreateDirectory(season);
        var kept = Path.Combine(season, "e01.mkv");
        File.WriteAllText(kept, "x");
        var probe = new FileSystemProbe();

        Assert.Equal(PathState.Exists, probe.Stat(kept));
        Assert.Equal(PathState.Missing, probe.Stat(Path.Combine(season, "e02.mkv")));
        Assert.Equal(PathState.Missing, probe.Stat(Path.Combine(_dir, "lib", "Gone", "Season 01", "e01.mkv")));
        Assert.Equal(PathState.Missing, probe.List(Path.Combine(_dir, "lib", "Gone")).State);

        var listing = probe.List(season);
        Assert.Equal(PathState.Exists, listing.State);
        Assert.Equal(new[] { "e01.mkv" }, listing.Names.ToArray());

        var root = Path.Combine(_dir, "lib");
        var ledger = NewLedger();
        var gone = Path.Combine(season, "e02.mkv");
        ledger.SetFlag(gone, "no_stream_info", Array.Empty<string>(), Now);
        Assert.Single(MissingFlagPruner.Prune(ledger, new[] { kept }, new[] { root }, probe));
    }
}
