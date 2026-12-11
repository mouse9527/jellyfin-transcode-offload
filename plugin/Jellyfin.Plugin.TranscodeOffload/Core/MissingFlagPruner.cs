using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>查一个路径的结果：明确存在、明确不存在（ENOENT / ENOTDIR），或者读不了（I/O 错误、没权限、NFS 超时等，不知道在不在）。</summary>
public enum PathState
{
    Exists,
    Missing,
    Unknown,
}

/// <summary>目录列表：<see cref="State"/> 为 <see cref="PathState.Exists"/> 时 <see cref="Names"/> 是目录里的条目名（不含路径）。</summary>
public sealed class DirListing
{
    public PathState State { get; init; }

    public IReadOnlySet<string> Names { get; init; } = new HashSet<string>(StringComparer.Ordinal);
}

/// <summary>文件系统探测（测试里换成假的）。实现必须区分「明确不存在」和「读不了」。</summary>
public interface IFileProbe
{
    PathState Stat(string path);

    DirListing List(string dir);
}

/// <summary>
/// 真实文件系统。<c>File.Exists</c> 在 I/O 错误时也返回 false，分不清「删了」和「读不到」，所以这里用会抛异常的接口：
/// <see cref="FileNotFoundException"/> / <see cref="DirectoryNotFoundException"/>（ENOENT、ENOTDIR）算明确不存在，
/// 其他异常（EIO、ESTALE、超时、没权限…）一律算读不了。
/// </summary>
public sealed class FileSystemProbe : IFileProbe
{
    public PathState Stat(string path)
    {
        try
        {
            File.GetAttributes(path);
            return PathState.Exists;
        }
        catch (Exception ex) when (ex is FileNotFoundException or DirectoryNotFoundException)
        {
            return PathState.Missing;
        }
        catch (Exception)
        {
            return PathState.Unknown;
        }
    }

    public DirListing List(string dir)
    {
        try
        {
            var names = new HashSet<string>(StringComparer.Ordinal);
            foreach (var entry in Directory.EnumerateFileSystemEntries(dir))
            {
                names.Add(Path.GetFileName(entry));
            }

            return new DirListing { State = PathState.Exists, Names = names };
        }
        catch (Exception ex) when (ex is DirectoryNotFoundException or FileNotFoundException)
        {
            return new DirListing { State = PathState.Missing };
        }
        catch (Exception)
        {
            return new DirListing { State = PathState.Unknown };
        }
    }
}

/// <summary>一条「待人工」标记在这一轮扫描后的去留。</summary>
public enum MissingFlagDecision
{
    /// <summary>Jellyfin 里还有这个路径的条目：照常由扫描评估决定去留，这里不动。</summary>
    StillInLibrary,

    /// <summary>文件还在（只是 Jellyfin 暂时没这个条目，例如还没扫到）：不动。</summary>
    FileStillExists,

    /// <summary>文件或它上面的某一级目录读不了（I/O 错误、没权限、超时），或者读到的结果前后矛盾：不知道是不是真删了，不动。</summary>
    AccessError,

    /// <summary>路径不在任何片库根目录下：判断不了挂载是否正常，不动。</summary>
    OutsideLibraryRoots,

    /// <summary>往上一直到片库根目录都明确不存在，或者读到的那一级目录是空的（可能是没挂上的挂载点）：不动。</summary>
    MountUnverified,

    /// <summary>Jellyfin 已经没有这个条目，文件明确不存在，并且上一级读得到的目录列出来不含它：清掉。</summary>
    Remove,
}

/// <summary>
/// M-816：清掉文件已删除的「待人工」标记。标记（<see cref="LedgerData.Flags"/>）只在扫描评估 Jellyfin 现有条目时才会写或清，
/// 文件删掉、Jellyfin 扫库把条目移除后，扫描再也不会走到这个路径，标记就一直留着。这里在一轮扫描完整跑完后，
/// 对照这一轮 Jellyfin 返回的条目和文件系统，按 <see cref="Decide"/> 的条件清掉这类标记。
/// 只看插件自己能看到的信息（Jellyfin 的条目列表、片库根目录、文件系统），不碰台账里的任务行。
/// </summary>
public static class MissingFlagPruner
{
    /// <summary>
    /// 判断一个标记路径能不能清。下面全部满足才清：
    /// ① 这一轮 Jellyfin 返回的条目里没有这个路径；
    /// ② 查文件得到「明确不存在」（读不了不算）；
    /// ③ 路径在某个片库根目录下。从文件所在目录开始往上找（最多到片库根目录）：途经的每一级目录都必须「明确不存在」
    ///    （整个文件夹删了），第一个读得到的目录必须列得出来、不是空的，并且列表里没有通往这个文件的那一级名字。
    ///    任何一级读不了（I/O 错误、没权限、超时）就不清；只认自己这条路径上的目录，不拿别的目录（例如同剧另一季）作证；
    ///    空目录不算证据（没挂上的挂载点就是空目录）。
    /// </summary>
    public static MissingFlagDecision Decide(string path, ISet<string> libraryPaths, IReadOnlyList<string> libraryRoots, IFileProbe probe)
    {
        if (libraryPaths.Contains(path))
        {
            return MissingFlagDecision.StillInLibrary;
        }

        switch (probe.Stat(path))
        {
            case PathState.Exists:
                return MissingFlagDecision.FileStillExists;
            case PathState.Unknown:
                return MissingFlagDecision.AccessError;
        }

        var root = RootOf(path, libraryRoots);
        if (root is null)
        {
            return MissingFlagDecision.OutsideLibraryRoots;
        }

        var child = path;
        var dir = Parent(path);
        while (dir is not null && IsUnderOrEqual(dir, root))
        {
            var listing = probe.List(dir);
            switch (listing.State)
            {
                case PathState.Unknown:
                    return MissingFlagDecision.AccessError;
                case PathState.Exists when listing.Names.Count == 0:
                    return MissingFlagDecision.MountUnverified;
                case PathState.Exists:
                    // 目录读得到、不是空的：列表里没有通往文件的那一级才算真删了；有就是前后矛盾（刚才说不存在），不清
                    return listing.Names.Contains(Name(child)) ? MissingFlagDecision.AccessError : MissingFlagDecision.Remove;
            }

            // 这一级目录明确不存在（整个文件夹删了），再往上一级确认；片库根目录本身不存在说明挂载有问题
            if (string.Equals(dir, root, StringComparison.Ordinal))
            {
                return MissingFlagDecision.MountUnverified;
            }

            child = dir;
            dir = Parent(dir);
        }

        return MissingFlagDecision.MountUnverified;
    }

    /// <summary>
    /// 对台账里的全部标记按 <see cref="Decide"/> 判断，清掉判为 <see cref="MissingFlagDecision.Remove"/> 的，返回清掉的（路径、原因）。
    /// Jellyfin 这一轮一个条目都没返回、或者一个片库根目录都没有时不做任何事（媒体库异常时不清）。同一目录只列一次。
    /// </summary>
    public static List<FlaggedItem> Prune(JobLedger ledger, IEnumerable<string> libraryPaths, IEnumerable<string> libraryRoots, IFileProbe probe)
    {
        var removed = new List<FlaggedItem>();
        var paths = new HashSet<string>(libraryPaths.Where(p => !string.IsNullOrEmpty(p)), StringComparer.Ordinal);
        var roots = libraryRoots
            .Where(r => !string.IsNullOrWhiteSpace(r))
            .Select(Normalize)
            .Where(r => r.Length > 0)
            .Distinct(StringComparer.Ordinal)
            .ToList();
        if (paths.Count == 0 || roots.Count == 0)
        {
            return removed;
        }

        var cached = new CachingProbe(probe);
        foreach (var flag in ledger.Snapshot().Flags)
        {
            if (Decide(flag.Path, paths, roots, cached) == MissingFlagDecision.Remove
                && ledger.ClearFlag(flag.Path, flag.Reason))
            {
                removed.Add(flag);
            }
        }

        return removed;
    }

    /// <summary>包含这个路径的最深的片库根目录；不在任何根目录下返回 null。</summary>
    internal static string? RootOf(string path, IReadOnlyList<string> roots)
        => roots
            .Select(Normalize)
            .Where(r => r.Length > 0 && path.StartsWith(r + "/", StringComparison.Ordinal))
            .OrderByDescending(r => r.Length)
            .FirstOrDefault();

    // 片库路径在 Linux 上，统一按 '/' 处理；根目录去掉结尾的 '/'（"/" 本身算无效根目录，不能拿整个文件系统当片库）
    private static string Normalize(string root) => root.TrimEnd('/');

    private static string? Parent(string path)
    {
        var i = path.LastIndexOf('/');
        return i > 0 ? path[..i] : null;
    }

    private static string Name(string path) => path[(path.LastIndexOf('/') + 1)..];

    private static bool IsUnderOrEqual(string dir, string root)
        => string.Equals(dir, root, StringComparison.Ordinal) || dir.StartsWith(root + "/", StringComparison.Ordinal);

    /// <summary>一轮里同一个目录只列一次（同一季常有好几条标记）。</summary>
    private sealed class CachingProbe : IFileProbe
    {
        private readonly IFileProbe _inner;
        private readonly Dictionary<string, DirListing> _lists = new(StringComparer.Ordinal);

        public CachingProbe(IFileProbe inner) => _inner = inner;

        public PathState Stat(string path) => _inner.Stat(path);

        public DirListing List(string dir)
        {
            if (!_lists.TryGetValue(dir, out var listing))
            {
                listing = _inner.List(dir);
                _lists[dir] = listing;
            }

            return listing;
        }
    }
}
