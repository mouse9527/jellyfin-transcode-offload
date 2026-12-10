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

/// <summary>一个父条目（播放列表 / 合集）里对备用版本的引用要怎么改，以及改之前、改之后父条目子项的完整样子。</summary>
public sealed class RefChange
{
    /// <summary>父条目里原来就没有主版本：把对备用版本的引用改成主版本。</summary>
    public const string MovedKind = "moved";

    /// <summary>父条目里已经有主版本：删掉对备用版本的引用（和 Jellyfin 自己合并版本时一样，避免重复）。</summary>
    public const string DroppedKind = "dropped";

    public Guid ParentId { get; set; }

    public string ParentName { get; set; } = string.Empty;

    public string Kind { get; set; } = MovedKind;

    /// <summary>改之前对备用版本的引用在父条目子项里的位置。</summary>
    public List<int> Indexes { get; set; } = new();

    /// <summary>改之前父条目子项的 id 序列（非手动加入的子项记 null）。</summary>
    public List<Guid?> Before { get; set; } = new();

    /// <summary>我们改完之后父条目子项的 id 序列。</summary>
    public List<Guid?> After { get; set; } = new();

    /// <summary>
    /// 我们保存父条目后它的修订时间（DateLastSaved）。12.4 的播放列表 / 合集条目没有单条 id（表主键是父条目 + 位置），
    /// 只看 id 序列分不出「用户删掉插件写的那条、又手动加回同一个成品」；但用户的每次增删都会经 UpdateToRepositoryAsync 保存父条目、
    /// 刷新这个时间。所以撤销要求 id 序列等于 <see cref="After"/> 且修订时间没变——两者都满足才能确认那几条还是插件写的。
    /// 保存后没来得及记下（中断）就为 null，此时不自动还原。
    /// </summary>
    public DateTime? AfterSavedUtc { get; set; }

    /// <summary>这一条已经改完并保存（只作记录；撤销按现状判断，不依赖它）。</summary>
    public bool Applied { get; set; }

    /// <summary>撤销时现状既不是改前也不是改后（用户之后动过这个列表），没法确认哪条是我们改的：保留现状，要人工核对。</summary>
    public bool NeedsManualCheck { get; set; }
}

/// <summary>撤销一条引用改写的结果。</summary>
public enum RefRestore
{
    /// <summary>现状就是改之前的样子（没改过或已经还原），不用写。</summary>
    AlreadyRestored,

    /// <summary>现状和我们改完的样子完全一致，已算出还原后的子项。</summary>
    Restored,

    /// <summary>现状被别人动过，确认不了哪条是我们改的：不写，报人工核对。</summary>
    NeedsManualCheck,
}

/// <summary>
/// 库内引用的改写和还原。纯函数，单测覆盖。<c>id</c> 对不该动的子项（非手动加入的）返回 null。
/// 只在能确认身份时改：撤销要求父条目现状和我们改完时记下的序列（<see cref="RefChange.After"/>）逐项一致。
/// </summary>
public static class RefEdits
{
    /// <summary>改之前：记下父条目子项的样子、对 from 的引用位置、改法和改完的样子。没有引用返回 null。</summary>
    public static RefChange? Plan<T>(Guid parentId, string parentName, IReadOnlyList<T> children, Func<T, Guid?> id, Guid from, Guid to)
    {
        var before = children.Select(id).ToList();
        var indexes = IndexesOf(before, from);
        if (indexes.Count == 0)
        {
            return null;
        }

        var kind = IndexesOf(before, to).Count > 0 ? RefChange.DroppedKind : RefChange.MovedKind;
        var after = kind == RefChange.MovedKind
            ? before.Select(g => g == from ? to : g).ToList()
            : before.Where(g => g != from).ToList();
        return new RefChange { ParentId = parentId, ParentName = parentName, Kind = kind, Indexes = indexes, Before = before, After = after };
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

    /// <summary>修订时间比较的容差（SQLite 存 7 位小数，回读应完全一致；留 1 毫秒防精度差，用户不可能在 1 毫秒内删了又加）。</summary>
    public static readonly TimeSpan RevisionTolerance = TimeSpan.FromMilliseconds(1);

    /// <summary>父条目从我们保存后没再被保存过（没人改过它）。</summary>
    public static bool Unchanged(RefChange c, DateTime parentSavedUtc)
        => c.AfterSavedUtc is DateTime saved && (parentSavedUtc - saved).Duration() < RevisionTolerance;

    /// <summary>
    /// 还原这一条。现状 = 改之前 → 不用写；现状 = 我们改完的样子、且父条目之后没被保存过 → 把记下的位置改回 / 补回备用版本；
    /// 其他情况（用户之后在这个列表里删过、加过、换过顺序，哪怕删了又加回同一个成品让序列看起来一样）认不出哪条是我们改的 → 不写，报人工核对。
    /// </summary>
    public static (RefRestore Outcome, List<T>? Children) Restore<T>(IReadOnlyList<T> children, Func<T, Guid?> id, Func<T, Guid, T> withId, Func<Guid, T> make, RefChange c, Guid alternate, DateTime parentSavedUtc)
    {
        var now = children.Select(id).ToList();
        if (now.SequenceEqual(c.Before))
        {
            return (RefRestore.AlreadyRestored, null);
        }

        if (!now.SequenceEqual(c.After) || !Unchanged(c, parentSavedUtc))
        {
            return (RefRestore.NeedsManualCheck, null);
        }

        var result = children.ToList();
        if (c.Kind == RefChange.MovedKind)
        {
            foreach (var i in c.Indexes)
            {
                result[i] = withId(result[i], alternate);
            }
        }
        else
        {
            // Indexes 是改之前的位置：从小到大插回去正好复原
            foreach (var i in c.Indexes.OrderBy(i => i))
            {
                result.Insert(i, make(alternate));
            }
        }

        return (RefRestore.Restored, result);
    }

    /// <summary>
    /// 核对一条引用改写。done：备用版本不该再被引用。rolled_back：现状要等于改之前；等于改完的样子算没恢复；
    /// 都不是（之后被人动过）报人工核对（第二个返回值为 true）。父条目没了也报问题。
    /// </summary>
    public static (string? Problem, bool Manual) Check(RefChange c, string step, IReadOnlyList<Guid?>? children, Guid alternate)
    {
        var who = "「" + c.ParentName + "」";
        if (children is null)
        {
            return (who + "（" + c.ParentId.ToString("N") + "）不在了，没法核对引用", true);
        }

        if (step == LinkJournal.Done)
        {
            return children.Any(g => g == alternate) ? (who + "里还引用着被藏起来的版本", false) : (null, false);
        }

        if (step == LinkJournal.RolledBack)
        {
            if (children.SequenceEqual(c.Before))
            {
                return (null, false);
            }

            if (children.SequenceEqual(c.After) && !c.NeedsManualCheck)
            {
                return (who + "里的引用还是改过的样子，没恢复", false);
            }

            return (who + "在链接之后被改动过，确认不了哪条引用是插件改的，没有自动还原：需人工核对（改前的样子见 Refs.Before）", true);
        }

        return (null, false);
    }

    private static List<int> IndexesOf(IReadOnlyList<Guid?> ids, Guid target)
    {
        var list = new List<int>();
        for (var i = 0; i < ids.Count; i++)
        {
            if (ids[i] == target)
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
    public const string NeedsManualCheck = "needs_manual_check";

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

            var manualDone = CheckRefs(j, parents, problems);
            return (problems.Count == 0 ? Linked : manualDone ? NeedsManualCheck : Mismatch, problems);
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

            var manualBack = CheckRefs(j, parents, problems);
            return (problems.Count == 0 ? Restored : manualBack ? NeedsManualCheck : Mismatch, problems);
        }

        problems.Add("链接做到「" + j.Step + "」就中断了，要撤销后重做");
        return (Interrupted, problems);
    }

    /// <summary>核对记下的引用；有确认不了身份的返回 true（整条报 needs_manual_check）。</summary>
    private static bool CheckRefs(LinkJournal j, IReadOnlyDictionary<Guid, IReadOnlyList<Guid?>?>? parents, List<string> problems)
    {
        var manual = false;
        if (parents is null)
        {
            return manual;
        }

        foreach (var c in j.Refs)
        {
            parents.TryGetValue(c.ParentId, out var children);
            var (problem, needsManual) = RefEdits.Check(c, j.Step, children, j.AlternateId);
            if (problem is not null)
            {
                problems.Add(problem);
                manual |= needsManual;
            }
        }

        return manual;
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

    /// <summary>linked / restored / interrupted / mismatch / missing / needs_manual_check / jellyfin_grouping。</summary>
    public string Status { get; set; } = string.Empty;

    public List<string> Problems { get; set; } = new();
}
