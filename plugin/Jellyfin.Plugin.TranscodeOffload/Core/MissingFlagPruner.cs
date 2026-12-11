using System;
using System.Collections.Generic;
using System.Linq;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>一条「待人工」标记在这一轮扫描后的去留。</summary>
public enum MissingFlagDecision
{
    /// <summary>Jellyfin 里还有这个路径的条目：照常由扫描评估决定去留，这里不动。</summary>
    StillInLibrary,

    /// <summary>文件还读得到（只是 Jellyfin 暂时没这个条目，例如还没扫到、或被挪出片库）：不动。</summary>
    FileStillExists,

    /// <summary>路径不在任何片库根目录下：判断不了挂载是否正常，不动。</summary>
    OutsideLibraryRoots,

    /// <summary>离它最近、还有别的 Jellyfin 条目的那一级目录里，一个文件都读不到（或者整个片库根目录下没有别的条目）：可能是 NAS 挂载断了，不动。</summary>
    MountUnverified,

    /// <summary>Jellyfin 已经没有这个条目、文件也不在，而且同一片库里能读到别的文件：清掉。</summary>
    Remove,
}

/// <summary>
/// M-816：清掉文件已删除的「待人工」标记。标记（<see cref="LedgerData.Flags"/>）只在扫描评估 Jellyfin 现有条目时才会写或清，
/// 文件删掉、Jellyfin 扫库把条目移除后，扫描再也不会走到这个路径，标记就一直留着。这里在一轮扫描完整跑完后，
/// 对照这一轮 Jellyfin 返回的条目和文件系统，按 <see cref="Decide"/> 的条件清掉这类标记。
/// 只看插件自己能看到的信息（Jellyfin 的条目列表、片库根目录、文件是否存在），不碰台账里的任务行。
/// </summary>
public static class MissingFlagPruner
{
    /// <summary>每一级目录里最多拿几个别的条目去确认「挂载是通的」。</summary>
    public const int MaxWitnessProbes = 3;

    /// <summary>
    /// 判断一个标记路径能不能清。三个条件同时满足才清：
    /// ① 这一轮 Jellyfin 返回的条目里没有这个路径；
    /// ② 文件不存在；
    /// ③ 路径在某个片库根目录下，并且从它的上一级目录往上找到根目录为止，第一个还有别的 Jellyfin 条目的目录里，
    ///    至少有一个条目的文件读得到（最多试 <see cref="MaxWitnessProbes"/> 个）。挂载断了时这些文件也读不到，就不清。
    /// </summary>
    public static MissingFlagDecision Decide(
        string path,
        ISet<string> libraryPaths,
        IReadOnlyList<string> libraryRoots,
        Func<string, bool> fileExists)
    {
        if (libraryPaths.Contains(path))
        {
            return MissingFlagDecision.StillInLibrary;
        }

        if (fileExists(path))
        {
            return MissingFlagDecision.FileStillExists;
        }

        var root = RootOf(path, libraryRoots);
        if (root is null)
        {
            return MissingFlagDecision.OutsideLibraryRoots;
        }

        // 从上一级目录往上走，直到片库根目录（含）。第一个下面还有别的 Jellyfin 条目的目录就是判断依据，不再往上找：
        // 离得最近的「邻居」都读不到，说明这一片可能整体不可见，往上找到别处能读的文件也不能证明这里是真删了。
        var dir = Parent(path);
        while (dir is not null && IsUnderOrEqual(dir, root))
        {
            var prefix = dir + "/";
            var witnesses = libraryPaths.Where(p => p.StartsWith(prefix, StringComparison.Ordinal)).Take(MaxWitnessProbes).ToList();
            if (witnesses.Count > 0)
            {
                return witnesses.Any(fileExists) ? MissingFlagDecision.Remove : MissingFlagDecision.MountUnverified;
            }

            if (string.Equals(dir, root, StringComparison.Ordinal))
            {
                break;
            }

            dir = Parent(dir);
        }

        return MissingFlagDecision.MountUnverified;
    }

    /// <summary>
    /// 对台账里的全部标记按 <see cref="Decide"/> 判断，清掉判为 <see cref="MissingFlagDecision.Remove"/> 的，返回清掉的（路径、原因）。
    /// Jellyfin 这一轮一个条目都没返回、或者一个片库根目录都没有时不做任何事（媒体库异常时不清）。
    /// </summary>
    public static List<FlaggedItem> Prune(
        JobLedger ledger,
        IEnumerable<string> libraryPaths,
        IEnumerable<string> libraryRoots,
        Func<string, bool> fileExists)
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

        foreach (var flag in ledger.Snapshot().Flags)
        {
            if (Decide(flag.Path, paths, roots, fileExists) == MissingFlagDecision.Remove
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

    private static bool IsUnderOrEqual(string dir, string root)
        => string.Equals(dir, root, StringComparison.Ordinal) || dir.StartsWith(root + "/", StringComparison.Ordinal);
}
