using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Serialization;

namespace Jellyfin.Plugin.TranscodeOffload.Core;

/// <summary>
/// 版本链接的日志：动数据库之前先记下两边原来的样子，每做完一步落一次盘（台账 ledger.json）。
/// 用途：中途失败（Jellyfin 重启、异常）后能撤回到原样再重做；停用 / 卸载插件前能把我们加的链接全部撤掉；
/// 撤销后能逐项核对是否恢复（<see cref="LinkAudit"/>）。
/// </summary>
public sealed class LinkJournal
{
    public const string Started = "started";
    public const string PrimarySaved = "primary_saved";
    public const string Moved = "moved";
    public const string AlternateSaved = "alternate_saved";

    /// <summary>要改的库内引用（播放列表、合集）已经逐条记进 <see cref="Refs"/>，还没开始改。</summary>
    public const string RefsPlanned = "refs_planned";

    /// <summary>记下的引用都改完了。</summary>
    public const string Rerouted = "rerouted";
    public const string Done = "done";
    public const string RolledBack = "rolled_back";

    /// <summary>output_primary / source_primary。</summary>
    public string Mode { get; set; } = string.Empty;

    public Guid PrimaryId { get; set; }

    public string PrimaryPath { get; set; } = string.Empty;

    public Guid AlternateId { get; set; }

    public string AlternatePath { get; set; } = string.Empty;

    /// <summary>链接前主版本自己的备用版本链接。</summary>
    public List<Guid> PrimaryPrevLinks { get; set; } = new();

    /// <summary>链接前主版本的 PrimaryVersionId（正常是 null）。</summary>
    public Guid? PrimaryPrevPrimaryId { get; set; }

    /// <summary>链接前备用版本自己带着的链接（链接时转给新主版本，撤销时还回去）。</summary>
    public List<Guid> AlternatePrevLinks { get; set; } = new();

    public Guid? AlternatePrevPrimaryId { get; set; }

    /// <summary>
    /// 本次链接实际要改 / 改过的库内引用（播放列表、合集里指向备用版本的条目），改之前先记下并落盘。
    /// 撤销时只还原这里记的父条目，不碰成品上别的引用。
    /// </summary>
    public List<RefChange> Refs { get; set; } = new();

    public string Step { get; set; } = Started;

    public DateTime StartedUtc { get; set; }

    public DateTime UpdatedUtc { get; set; }

    /// <summary>链接做了一半（不是做完、也不是已撤销）。</summary>
    [JsonIgnore]
    public bool Interrupted => Step != Done && Step != RolledBack;
}

/// <summary>一个父条目（播放列表 / 合集）里对备用版本的引用要怎么改。</summary>
public sealed class RefChange
{
    /// <summary>父条目里原来就没有主版本：把对备用版本的引用改成主版本。</summary>
    public const string MovedKind = "moved";

    /// <summary>父条目里已经有主版本：删掉对备用版本的引用（和 Jellyfin 自己合并版本时一样，避免重复）。</summary>
    public const string DroppedKind = "dropped";

    public Guid ParentId { get; set; }

    public string ParentName { get; set; } = string.Empty;

    public string Kind { get; set; } = MovedKind;

    /// <summary>改之前对备用版本的引用在父条目子项里的位置（撤销时按原位还原）。</summary>
    public List<int> Indexes { get; set; } = new();

    /// <summary>这一条已经改完并保存（只作记录；撤销按现状判断，不依赖它）。</summary>
    public bool Applied { get; set; }
}

/// <summary>
/// 库内引用的改写和还原。纯函数，单测覆盖。<c>id</c> 对不该动的子项（非手动加入的）返回 null。
/// </summary>
public static class RefEdits
{
    /// <summary>改之前：记下父条目里对 from 的引用位置，判断是改指向还是删掉。没有引用返回 null。</summary>
    public static RefChange? Plan<T>(Guid parentId, string parentName, IReadOnlyList<T> children, Func<T, Guid?> id, Guid from, Guid to)
    {
        var indexes = IndexesOf(children, id, from);
        if (indexes.Count == 0)
        {
            return null;
        }

        return new RefChange
        {
            ParentId = parentId,
            ParentName = parentName,
            Kind = IndexesOf(children, id, to).Count > 0 ? RefChange.DroppedKind : RefChange.MovedKind,
            Indexes = indexes,
        };
    }

    /// <summary>按记下的方案改：moved 把 from 换成 to，dropped 删掉 from。</summary>
    public static List<T> Forward<T>(IReadOnlyList<T> children, Func<T, Guid?> id, Func<T, Guid, T> withId, RefChange c, Guid from, Guid to)
    {
        var result = new List<T>(children.Count);
        foreach (var child in children)
        {
            if (id(child) == from)
            {
                if (c.Kind == RefChange.MovedKind)
                {
                    result.Add(withId(child, to));
                }

                continue;
            }

            result.Add(child);
        }

        return result;
    }

    /// <summary>
    /// 还原这一条：父条目里对备用版本的引用数量回到改之前。幂等——已经够数就返回 null（不用保存）。
    /// moved：把本次改过去的主版本引用换回备用版本（优先原位置，只换缺的数量，用户后来自己加的主版本引用尽量不动）；
    /// dropped：在原位置补回备用版本的引用。
    /// </summary>
    public static List<T>? Restore<T>(IReadOnlyList<T> children, Func<T, Guid?> id, Func<T, Guid, T> withId, Func<Guid, T> make, RefChange c, Guid primary, Guid alternate)
    {
        var missing = c.Indexes.Count - IndexesOf(children, id, alternate).Count;
        if (missing <= 0)
        {
            return null;
        }

        var result = children.ToList();
        if (c.Kind == RefChange.MovedKind)
        {
            var onPrimary = IndexesOf(children, id, primary);
            var picks = onPrimary.Where(c.Indexes.Contains).Concat(onPrimary.Where(i => !c.Indexes.Contains(i))).Take(missing).ToList();
            if (picks.Count == 0)
            {
                return null;
            }

            foreach (var i in picks)
            {
                result[i] = withId(result[i], alternate);
            }

            return result;
        }

        foreach (var i in c.Indexes.OrderBy(i => i).Take(missing))
        {
            result.Insert(Math.Min(i, result.Count), make(alternate));
        }

        return result;
    }

    /// <summary>核对一条引用改写：done 时备用版本不该再被引用；rolled_back 时引用数量回到改之前。父条目没了返回问题。</summary>
    public static string? Check(RefChange c, string step, IReadOnlyList<Guid?>? children, Guid primary, Guid alternate)
    {
        var who = "「" + c.ParentName + "」";
        if (children is null)
        {
            return who + "（" + c.ParentId.ToString("N") + "）不在了，没法核对引用";
        }

        var onAlternate = children.Count(g => g == alternate);
        if (step == LinkJournal.Done)
        {
            if (onAlternate > 0)
            {
                return who + "里还引用着被藏起来的版本";
            }

            if (c.Kind == RefChange.MovedKind && !children.Any(g => g == primary))
            {
                return who + "里对这部片的引用丢了";
            }

            return null;
        }

        if (step == LinkJournal.RolledBack && onAlternate < c.Indexes.Count)
        {
            return who + "里的引用没恢复（应有 " + c.Indexes.Count + " 条，现有 " + onAlternate + " 条）";
        }

        return null;
    }

    private static List<int> IndexesOf<T>(IReadOnlyList<T> children, Func<T, Guid?> id, Guid target)
    {
        var list = new List<int>();
        for (var i = 0; i < children.Count; i++)
        {
            if (id(children[i]) == target)
            {
                list.Add(i);
            }
        }

        return list;
    }
}

/// <summary>一个版本条目在数据库里的现状（核对用）。</summary>
public sealed class VersionState
{
    public bool Exists { get; init; }

    public Guid? PrimaryVersionId { get; init; }

    public IReadOnlyList<Guid> LinkedIds { get; init; } = Array.Empty<Guid>();
}

/// <summary>核对链接日志和数据库现状是否一致。纯函数，单测覆盖。</summary>
public static class LinkAudit
{
    public const string Linked = "linked";
    public const string Restored = "restored";
    public const string Interrupted = "interrupted";
    public const string Mismatch = "mismatch";
    public const string Missing = "missing";

    /// <param name="parents">记下的引用父条目的现状：父条目 id → 它的手动子项 id（不在了为 null）。没传就不核对引用。</param>
    public static (string Status, List<string> Problems) Check(LinkJournal j, VersionState primary, VersionState alternate, IReadOnlyDictionary<Guid, IReadOnlyList<Guid?>?>? parents = null)
    {
        var problems = new List<string>();
        if (!primary.Exists || !alternate.Exists)
        {
            if (!primary.Exists)
            {
                problems.Add("主版本条目不在了：" + j.PrimaryPath);
            }

            if (!alternate.Exists)
            {
                problems.Add("备用版本条目不在了：" + j.AlternatePath);
            }

            return (Missing, problems);
        }

        if (j.Step == LinkJournal.Done)
        {
            if (primary.PrimaryVersionId is not null)
            {
                problems.Add("主版本自己又挂在别的条目下");
            }

            if (!primary.LinkedIds.Contains(j.AlternateId))
            {
                problems.Add("主版本的版本列表里没有备用版本");
            }

            if (alternate.PrimaryVersionId != j.PrimaryId)
            {
                problems.Add("备用版本没有指向主版本");
            }

            CheckRefs(j, parents, problems);
            return (problems.Count == 0 ? Linked : Mismatch, problems);
        }

        if (j.Step == LinkJournal.RolledBack)
        {
            if (primary.PrimaryVersionId != j.PrimaryPrevPrimaryId)
            {
                problems.Add("主版本的 PrimaryVersionId 没恢复");
            }

            if (!SameSet(primary.LinkedIds, j.PrimaryPrevLinks))
            {
                problems.Add("主版本的版本列表没恢复");
            }

            if (alternate.PrimaryVersionId != j.AlternatePrevPrimaryId)
            {
                problems.Add("备用版本的 PrimaryVersionId 没恢复");
            }

            if (!SameSet(alternate.LinkedIds, j.AlternatePrevLinks))
            {
                problems.Add("备用版本的版本列表没恢复");
            }

            CheckRefs(j, parents, problems);
            return (problems.Count == 0 ? Restored : Mismatch, problems);
        }

        problems.Add("链接做到「" + j.Step + "」就中断了，要撤销后重做");
        return (Interrupted, problems);
    }

    private static void CheckRefs(LinkJournal j, IReadOnlyDictionary<Guid, IReadOnlyList<Guid?>?>? parents, List<string> problems)
    {
        if (parents is null)
        {
            return;
        }

        foreach (var c in j.Refs)
        {
            parents.TryGetValue(c.ParentId, out var children);
            if (RefEdits.Check(c, j.Step, children, j.PrimaryId, j.AlternateId) is { } problem)
            {
                problems.Add(problem);
            }
        }
    }

    private static bool SameSet(IEnumerable<Guid> a, IEnumerable<Guid> b)
        => new HashSet<Guid>(a).SetEquals(b);
}

/// <summary>链接核对接口的一行。</summary>
public sealed class LinkAuditRow
{
    public string Key { get; set; } = string.Empty;

    public string Name { get; set; } = string.Empty;

    public string Mode { get; set; } = string.Empty;

    public string? Step { get; set; }

    public Guid? PrimaryId { get; set; }

    public string? PrimaryPath { get; set; }

    public Guid? AlternateId { get; set; }

    public string? AlternatePath { get; set; }

    /// <summary>本次链接记下的播放列表 / 合集引用改写（卸载后手工恢复用）。</summary>
    public List<RefChange> Refs { get; set; } = new();

    /// <summary>linked / restored / interrupted / mismatch / missing / jellyfin_grouping。</summary>
    public string Status { get; set; } = string.Empty;

    public List<string> Problems { get; set; } = new();
}
