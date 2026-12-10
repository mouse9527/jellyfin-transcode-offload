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

    public string Step { get; set; } = Started;

    public DateTime StartedUtc { get; set; }

    public DateTime UpdatedUtc { get; set; }

    /// <summary>链接做了一半（不是做完、也不是已撤销）。</summary>
    [JsonIgnore]
    public bool Interrupted => Step != Done && Step != RolledBack;

    /// <summary>撤销时要不要把库内引用（播放列表、合集）从主版本改回备用版本：只有原片被藏起来（成品当主版本）且已经改过引用时。</summary>
    [JsonIgnore]
    public bool NeedsRerouteBack => Mode == "output_primary" && (Step == Rerouted || Step == Done);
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

    public static (string Status, List<string> Problems) Check(LinkJournal j, VersionState primary, VersionState alternate)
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

            return (problems.Count == 0 ? Restored : Mismatch, problems);
        }

        problems.Add("链接做到「" + j.Step + "」就中断了，要撤销后重做");
        return (Interrupted, problems);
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

    /// <summary>linked / restored / interrupted / mismatch / missing / jellyfin_grouping。</summary>
    public string Status { get; set; } = string.Empty;

    public List<string> Problems { get; set; } = new();
}
